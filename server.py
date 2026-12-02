"""
GrantPass backend — real HTTP API, no framework dependency (pure stdlib
http.server), so it runs anywhere Python 3 runs with zero installs beyond
psycopg2-binary (see requirements.txt) for the Postgres connection.

Run:
    python3 server.py
    (listens on http://0.0.0.0:8420 by default; override with PORT env var)

See README.md for the full API reference and curl examples.
"""
import datetime
import json
import urllib.parse
import os
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import auth
import db
import demo_scoring
import parsing
import scoring
import candid_seal
import os_sync
import growth
import legacy

db.init_db()

def json_response(handler, status, payload):
    body = json.dumps(payload, default=str).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(body)

def get_auth_user(handler):
    header = handler.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return auth.verify_token(header[7:])

def get_integration_user(handler):
    """Service-to-service access for the operations app (FIOS). The caller
    sends X-Integration-Key = INTEGRATION_KEY and acts as the console user
    whose email is INTEGRATION_USER_EMAIL (Franklin's console login), so
    clients it creates appear in his console. None if not configured."""
    key = os.environ.get("INTEGRATION_KEY") or ""
    email = (os.environ.get("INTEGRATION_USER_EMAIL") or "").strip().lower()
    provided = handler.headers.get("X-Integration-Key", "")
    if not (key and provided and hmac_compare(provided, key)):
        return None
    conn = db.get_conn()
    row = None
    if email:
        row = conn.execute("SELECT id FROM users WHERE lower(email)=?", (email,)).fetchone()
    if not row:
        # Not set (or no such login): act as the console account that holds
        # the most clients, which is Franklin's working account. The email it
        # resolved to is reported back by GET /integration/orgs ("actingAs").
        row = conn.execute(
            "SELECT u.id FROM users u LEFT JOIN organizations o ON o.user_id = u.id "
            "GROUP BY u.id ORDER BY COUNT(o.id) DESC, u.id ASC LIMIT 1"
        ).fetchone()
    conn.close()
    return row["id"] if row else None


DIM_TO_SITE_KEY = {"financial": "revenue"}  # console key -> website key
DIM_KEY_BY_NAME = {  # dimension name -> console key (the plan's "dimension")
    "Strategy and Positioning": "strategy", "Program and Impact Evidence": "program",
    "Revenue and Financial Health": "financial", "Leadership and Organizational Capacity": "leadership",
    "Operations and Infrastructure": "operations", "Partnerships and Ecosystem": "partnerships",
    "Governance and Risk": "governance",
}


def org_summary(conn, org_id):
    """What FIOS needs to know about a linked client after any change."""
    org = conn.execute("SELECT * FROM organizations WHERE id=?", (org_id,)).fetchone()
    if not org or not org["external_ref"]:
        return None
    r = score_org(conn, org_id)
    try:
        record = json.loads(org["diagnostic_record"] or "{}")
    except Exception:
        record = {}
    dims = r.get("dimensions") or []
    scored = [d for d in dims if "neutral default" not in (d.get("note") or "").lower()]
    low = min(scored or dims, key=lambda d: d["score"]) if dims else None
    return {
        "externalRef": org["external_ref"],
        "orgId": org_id,
        "name": org["name"],
        "stage": r.get("stage"),
        "overall": r.get("overall"),
        "decision": (r.get("decisionBand") or {}).get("decision"),
        "lowestDimension": low["name"] if low else None,
        "dimensions": [{"name": d["name"], "score": d["score"], "liftTarget": d["liftTarget"]} for d in dims],
        "record": record,
        "nextSessionAt": org["next_session_at"] or "",
        "nextSessionNote": org["next_session_note"] or "",
        "plan": _plan_for_fios(conn, org),
        "comparison": _comparison_for_fios(conn, org, r),
        "perception": {k: v for k, v in perception_summary(conn, org_id).items() if k in ("respondents", "byRole", "dimensions")},
        "growth": _growth_for_fios(conn, org_id),
        "gapFirst": gap_first(r),
        "legacy": _legacy_for_fios(conn, org_id),
    }


def _legacy_for_fios(conn, org_id):
    try:
        lg = legacy_for(conn, org_id)
    except Exception:  # noqa: BLE001 - the summary must still go out
        return None
    if not lg or not lg.get("known"):
        return None
    return {"met": lg["met"], "total": lg["total"], "missing": [x["name"] for x in lg["items"] if not x["met"]]}


def growth_for(conn, org_id):
    """The Growth Pathway assessment for an org: its saved inputs, the latest
    filed financials to fill gaps, and the first and latest scores so stage
    movement shows. None when nothing is known yet."""
    row = conn.execute("SELECT inputs_json, updated_at FROM growth_profiles WHERE org_id=?", (org_id,)).fetchone()
    inputs = _json(row["inputs_json"], {}) if row else {}
    snap = conn.execute(
        "SELECT * FROM financial_snapshots WHERE org_id=? ORDER BY ingested_at DESC LIMIT 1", (org_id,)
    ).fetchone()
    if not row and not snap:
        return None
    result = growth.assess(inputs, dict(snap) if snap else None)
    hist = conn.execute(
        "SELECT stage, score, computed_at FROM growth_history WHERE org_id=? ORDER BY computed_at ASC, id ASC", (org_id,)
    ).fetchall()
    result["history"] = [dict(h) for h in hist]
    if hist:
        result["baseline"] = {"stage": hist[0]["stage"], "score": hist[0]["score"], "at": hist[0]["computed_at"]}
    result["updatedAt"] = row["updated_at"] if row else None
    return result


def legacy_for(conn, org_id):
    """Legacy Readiness for an org (see legacy.py): saved markers, with
    reserves and the Candid Seal filled from records when not entered."""
    org = conn.execute("SELECT * FROM organizations WHERE id=?", (org_id,)).fetchone()
    if not org:
        return None
    row = conn.execute("SELECT inputs_json, updated_at FROM legacy_profiles WHERE org_id=?", (org_id,)).fetchone()
    snap = conn.execute("SELECT * FROM financial_snapshots WHERE org_id=? ORDER BY ingested_at DESC LIMIT 1", (org_id,)).fetchone()
    result = legacy.assess(_json(row["inputs_json"], {}) if row else {}, dict(snap) if snap else None,
                           org["candid_seal"] if "candid_seal" in org.keys() else "")
    hist = conn.execute("SELECT met, computed_at FROM legacy_history WHERE org_id=? ORDER BY computed_at ASC, id ASC", (org_id,)).fetchall()
    result["history"] = [dict(h) for h in hist]
    result["updatedAt"] = row["updated_at"] if row else None
    return result


def gap_first(r):
    """The gap that will break first under the one published rule, from a
    score_org() result. Unscored (neutral default) areas are left out."""
    if not r:
        return None
    stage = r.get("stage") or scoring.DEFAULT_STAGE
    names = {d["key"]: d["name"] for d in scoring.DIMENSIONS}
    scored = {d_key: sc for d_key, sc in (r.get("dimensionScores") or {}).items()
              if not any(d["name"] == names.get(d_key) and "neutral default" in (d.get("note") or "").lower() for d in r.get("dimensions") or [])}
    g = legacy.gap_rule(scored, stage, scoring.STAGE_WEIGHTS[stage], scoring.HARD_GATES[stage])
    if g:
        g["name"] = names.get(g["key"], g["key"])
    return g


def validation_record(conn, user_id):
    """Self vs verified across every client of this account, plus outcomes."""
    orgs = conn.execute("SELECT id, self_scores, stage FROM organizations WHERE user_id=?", (user_id,)).fetchall()
    pairs, outcomes = [], []
    for o in orgs:
        self_s = _json(o["self_scores"] or "", {})
        if self_s:
            r = score_org(conn, o["id"]) or {}
            manual = conn.execute("SELECT dimensions_json FROM manual_dimensions WHERE org_id=?", (o["id"],)).fetchone()
            verified = {}
            if manual:
                verified.update(_json(manual["dimensions_json"], {}))
            if r.get("financialSourced"):
                verified["financial"] = (r.get("dimensionScores") or {}).get("financial")
            if r.get("governanceSourced"):
                verified["governance"] = (r.get("dimensionScores") or {}).get("governance")
            mapped = {legacy.SELF_TO_DIM[k]: v for k, v in self_s.items() if k in legacy.SELF_TO_DIM}
            verified = {k: v for k, v in verified.items() if isinstance(v, (int, float))}
            if verified:
                stage = r.get("stage") or scoring.DEFAULT_STAGE
                w, gt = scoring.STAGE_WEIGHTS[stage], scoring.HARD_GATES[stage]
                sg = legacy.gap_rule({k: v for k, v in mapped.items() if k in verified}, stage, w, gt)
                vg = legacy.gap_rule(verified, stage, w, gt)
                pairs.append({"self": mapped, "verified": verified, "selfGap": sg and sg["key"], "verifiedGap": vg and vg["key"]})
        for oc in conn.execute("SELECT kind, overall FROM client_milestones WHERE org_id=?", (o["id"],)).fetchall():
            outcomes.append(dict(oc))
        # Grant results already logged against funders (the outcomes table).
        for gr in conn.execute("SELECT result, score_at_time FROM outcomes WHERE org_id=?", (o["id"],)).fetchall():
            res = str(gr["result"] or "").lower()
            if res == "pending":
                continue
            kind = "grant_won" if res in ("awarded", "won", "funded", "approved") else "grant_declined" if res in ("declined", "rejected", "denied", "lost") else "other"
            outcomes.append({"kind": kind, "overall": gr["score_at_time"]})
    return legacy.validation_summary(pairs, outcomes)


def case_study(conn, org):
    """A first draft of a client case study, in Markdown, from what the
    system already holds: the starting and current scores, the Growth
    Pathway's movement, the constraint, and the 90-day plan's results.
    Bracketed parts are for Franklin and the client to fill in; nothing is
    published without the client's written approval."""
    org_id = org["id"]
    readiness = score_org(conn, org_id) or {}
    bundle = plan_bundle(conn, org)
    plan, st, record = bundle.get("plan") or {}, bundle.get("status") or {}, _json(org["diagnostic_record"] or "", {})
    cmp = score_comparison(conn, org_id, readiness, plan.get("startDate") or "")
    g = growth_for(conn, org_id) or {}
    name = org["name"]
    lines = [f"# Case study: {name}", "", "*Draft from InstitutionalOS. Bracketed parts need filling in. Share only after {name} approves the final text in writing.*".format(name=name), ""]
    lines += ["## The situation", ""]
    lines.append(f"[One or two sentences: who {name} serves, its size, and the decision it faced.]")
    if record.get("presentingProblem"):
        lines.append(f"They came to us about: {record['presentingProblem']}.")
    if record.get("verifiedConstraint"):
        lines.append(f"What the Diagnostic found was holding them back: {record['verifiedConstraint']}.")
    lines += ["", "## What we did", ""]
    if g.get("stage"):
        start = (g.get("baseline") or {})
        lines.append(f"- Placed {name} at growth stage {start.get('stage', g['stage'])} and scored its readiness across structure, money, fundraising, board and compliance.")
    lines.append("- Verified the evidence behind every score and named the constraint to fix first.")
    if plan.get("target"):
        lines.append(f"- Set a 90-day target: {plan['target']}.")
    if st.get("actionsTotal"):
        lines.append(f"- Worked a plan of {st['actionsTotal']} actions with the leadership team.")
    lines += ["", "## Results", ""]
    if cmp and cmp.get("overallChange") is not None:
        lines.append(f"- Overall score: {cmp['overallBefore']:g} to {cmp['overallAfter']:g} ({cmp['overallChange']:+g}) since {cmp['baselineDate']}.")
        best = sorted(cmp.get("dimensions") or [], key=lambda d: -d["change"])[:2]
        for d in best:
            if d["change"] > 0:
                lines.append(f"- {d['name']}: {d['before']:g} to {d['after']:g} ({d['change']:+g}).")
    if g.get("stage") and g.get("baseline") and len(g.get("history") or []) > 1:
        b = g["baseline"]
        lines.append(f"- Stage Readiness Score: {b['score']} to {g['score']} of 20 (stage {b['stage']} to stage {g['stage']}).")
    if st.get("actionsTotal"):
        lines.append(f"- {st.get('actionsDone', 0)} of {st['actionsTotal']} plan actions finished.")
    lines.append("- [The one number they'd repeat: months of reserves, dollars raised against goal, a hire made and funded.]")
    lines += ["", "## In their words", "", "> [Quote from the 90-day results interview.]", ">", "> [Name, title]", "",
              "## What's next", "", f"[{name}'s next gate on the Growth Pathway" + (f": {g['nextHires'][0]['name']}" if g.get('nextHires') else "") + ".]", "",
              "*Prepared by Frankly Inspired and Associates. Planning guidance, not legal or accounting advice.*"]
    return {"markdown": "\n".join(lines), "hasComparison": bool(cmp), "hasGrowthMovement": bool(g.get("baseline") and len(g.get("history") or []) > 1)}


def _growth_for_fios(conn, org_id):
    try:
        g = growth_for(conn, org_id)
    except Exception:  # noqa: BLE001 - the summary must still go out
        return None
    if not g or not g.get("stage"):
        return None
    return {k: g.get(k) for k in ("stage", "stageName", "score", "outOf", "band", "baseline", "nextStage")} | {
        "pillars": [{"name": p["name"], "score": p["score"]} for p in g["pillars"]],
        "nextHires": [h["name"] for h in g["nextHires"]],
        "fundraising": g["fundraising"]["strategy"],
        "boardGaps": g["board"]["gaps"][:5],
    }


def _comparison_for_fios(conn, org, readiness):
    """Before and after scores for the outcomes report in FIOS (None until there is an earlier baseline)."""
    try:
        start = (plan_bundle(conn, org)["plan"] or {}).get("startDate") or ""
        return score_comparison(conn, org["id"], readiness, start)
    except Exception:  # noqa: BLE001 - the summary must still go out
        return None


def _plan_for_fios(conn, org):
    b = plan_bundle(conn, org)
    st = dict(b["status"])
    st["target"] = b["plan"].get("target", "")
    st["baseline"] = b["plan"].get("baseline", "")
    return st


# ---------- Several perspectives: the leader survey ----------
# The same 21 practices as the website's free self-assessment (3 per
# dimension), so a leader's rating and a visitor's self-score mean the same
# thing. Answers 1-5: Not in place, Talked about, Informal, Documented,
# Verified -> 0/25/50/75/100.
SURVEY_ITEMS = [{"id": "p1q1", "dim": "strategy", "text": "Our organization has a clear, written strategic plan that guides major decisions."}, {"id": "p1q2", "dim": "strategy", "text": "Leadership regularly reviews organizational risks and has a plan to address them."}, {"id": "p1q3", "dim": "strategy", "text": "We have a defined sustainability roadmap for the next 1-3 years."}, {"id": "p2q1", "dim": "revenue", "text": "We track how much of our budget depends on any single funder, and act before one source grows too large a share."}, {"id": "p2q2", "dim": "revenue", "text": "We have active strategies for grants, corporate partnerships, and earned or contracted revenue."}, {"id": "p2q3", "dim": "revenue", "text": "We track and forecast our revenue pipeline at least quarterly."}, {"id": "p3q1", "dim": "leadership", "text": "Roles and performance expectations are clearly defined across the organization."}, {"id": "p3q2", "dim": "leadership", "text": "Leadership has a plan for developing staff and building bench strength."}, {"id": "p3q3", "dim": "leadership", "text": "The board and executive team agree on strategic priorities in writing and revisit them together at least once a year."}, {"id": "p4q1", "dim": "operations", "text": "We use consistent systems (CRM, project management, etc.) to track our work and data."}, {"id": "p4q2", "dim": "operations", "text": "We have KPIs or dashboards that leadership reviews regularly."}, {"id": "p4q3", "dim": "operations", "text": "Our operational workflows are documented well enough that a new hire could follow them."}, {"id": "p5q1", "dim": "partnerships", "text": "We maintain active partnerships across sectors (education, workforce, government, corporate, community) and know what each one contributes."}, {"id": "p5q2", "dim": "partnerships", "text": "We have a deliberate strategy for building and stewarding partnerships, not just ad hoc relationships."}, {"id": "p5q3", "dim": "partnerships", "text": "Our key partnerships are formalized (MOUs or agreements) where appropriate."}, {"id": "p6q1", "dim": "program", "text": "Each major program has a written logic model or theory of change linking its activities to the outcomes we expect."}, {"id": "p6q2", "dim": "program", "text": "We regularly collect outcome data (changes in participants\u2019 lives), not just outputs such as people served or sessions held."}, {"id": "p6q3", "dim": "program", "text": "We use our results to improve or change programs, and could show a funder an example of when we did."}, {"id": "p7q1", "dim": "governance", "text": "Our board has adopted the core policies Form 990 asks about: conflict of interest, whistleblower, and document retention."}, {"id": "p7q2", "dim": "governance", "text": "The full board receives our Form 990 before it\u2019s filed and reviews our annual financial statements or audit."}, {"id": "p7q3", "dim": "governance", "text": "The board formally evaluates the executive director at least once a year."}]
SURVEY_ROLES = ("executive", "board", "staff", "other")
SITE_DIM_KEYS = ("strategy", "program", "revenue", "leadership", "operations", "partnerships", "governance")


def perception_summary(conn, org_id):
    rows = conn.execute("SELECT id, role, name, dim_scores, created_at FROM perception_responses WHERE org_id=? ORDER BY id", (org_id,)).fetchall()
    out = {"respondents": len(rows), "byRole": {}, "dimensions": {}, "responses": []}
    per = {k: [] for k in SITE_DIM_KEYS}
    for r in rows:
        out["byRole"][r["role"] or "other"] = out["byRole"].get(r["role"] or "other", 0) + 1
        ds = _json(r["dim_scores"], {})
        for k in SITE_DIM_KEYS:
            if isinstance(ds.get(k), (int, float)):
                per[k].append(ds[k])
        out["responses"].append({"id": r["id"], "role": r["role"], "name": r["name"], "createdAt": r["created_at"]})
    for k, vals in per.items():
        if vals:
            out["dimensions"][k] = {"avg": round(sum(vals) / len(vals)), "min": round(min(vals)), "max": round(max(vals)), "n": len(vals)}
    return out


# ---------- 90-Day Improvement Plan (execute, review, standardize) ----------
ACTION_STATUSES = ("not_started", "in_progress", "blocked", "done")
REVIEW_KINDS = ("weekly", "monthly", "day90", "month6")
SIGNS = ("yes", "mixed", "no", "")


def _today():
    return datetime.date.today().isoformat()


def _add_days(iso, days):
    try:
        return (datetime.date.fromisoformat(iso[:10]) + datetime.timedelta(days=days)).isoformat()
    except Exception:
        return ""


def _nice(iso):
    try:
        d = datetime.date.fromisoformat(iso[:10])
        return d.strftime("%b ") + str(d.day) + ("" if d.year == datetime.date.today().year else d.strftime(", %Y"))
    except Exception:
        return iso


def _json(text, fallback):
    try:
        v = json.loads(text or "")
        return v if isinstance(v, type(fallback)) else fallback
    except Exception:
        return fallback


def action_row(r):
    return {"id": r["id"], "title": r["title"], "owner": r["owner"] or "", "dueDate": r["due_date"] or "",
            "doneEvidence": r["done_evidence"] or "", "status": r["status"] or "not_started", "note": r["note"] or "",
            "position": r["position"] or 0, "updatedBy": r["updated_by"] or "", "updatedAt": r["updated_at"],
            "completedAt": r["completed_at"]}


def review_row(r):
    return {"id": r["id"], "kind": r["kind"], "reviewDate": r["review_date"], "completed": r["completed"] or "",
            "blocked": r["blocked"] or "", "evidenceAdded": r["evidence_added"] or "",
            "decisionNeeded": r["decision_needed"] or "", "nextSteps": r["next_steps"] or "",
            "signsMoving": r["signs_moving"] or "", "diagnosisHolds": r["diagnosis_holds"],
            "planChange": r["plan_change"] or "", "byWhom": r["by_whom"] or "", "createdAt": r["created_at"],
            "held": _json(r["held"] if "held" in r.keys() else "", {})}


STANDARDIZE_KEYS = ("documented", "owner", "usedConsistently", "trained", "measured")


def plan_bundle(conn, org):
    """The plan header, its actions, recent reviews, and a computed status
    with ONE next action. Used by the console, the client portal, and the
    summary pushed to FIOS, so all three show the same thing."""
    org_id = org["id"]
    keys = org.keys()
    plan = _json(org["improvement_plan"] if "improvement_plan" in keys else "", {})
    record = _json(org["diagnostic_record"] if "diagnostic_record" in keys else "", {})
    actions = [action_row(r) for r in conn.execute(
        "SELECT * FROM plan_actions WHERE org_id=? ORDER BY position, id", (org_id,)).fetchall()]
    reviews = [review_row(r) for r in conn.execute(
        "SELECT * FROM plan_reviews WHERE org_id=? ORDER BY review_date DESC, id DESC LIMIT 40", (org_id,)).fetchall()]
    today = _today()
    start = plan.get("startDate") or ""
    review90 = _add_days(start, 90) if start else ""
    closeout = record.get("closeout") or {}
    reassess = closeout.get("reassessOn") or (_add_days(start, 182) if start else "")
    done = [a for a in actions if a["status"] == "done"]
    blocked = [a for a in actions if a["status"] == "blocked"]
    overdue = [a for a in actions if a["status"] != "done" and a["dueDate"] and a["dueDate"] < today]
    last_review = reviews[0]["reviewDate"] if reviews else ""
    day90_done = any(r["kind"] == "day90" for r in reviews)
    month6_done = any(r["kind"] == "month6" for r in reviews)
    active = bool(start) and plan.get("status", "active") != "closed"
    # Closing the engagement (see engagement_close): after the six-month
    # reassessment, then a check-in a year after closing.
    closed_on = closeout.get("closedOn") or ""
    year_on = closeout.get("yearCheckinOn") or ""
    year_done = bool(closed_on) and bool(conn.execute(
        "SELECT 1 FROM client_milestones WHERE org_id=? AND kind='year_checkin' AND created_at >= ?", (org_id, closed_on)).fetchone())
    close_due = bool(start) and not closed_on and month6_done
    # A weekly check-in is due once the plan is a week old and nothing has
    # been logged in the last 7 days (any review kind counts).
    since = last_review or start
    weekly_due = bool(active and not day90_done and since and _add_days(since, 7) and _add_days(since, 7) <= today)
    std = closeout.get("standardize") or {}
    std_done = sum(1 for k in STANDARDIZE_KEYS if std.get(k) is True)

    # One next action, in priority order.
    if closed_on:
        nxt = ({"kind": "year1", "text": "One-year check-in: rescore, update Legacy Readiness, and log what happened"}
               if year_on and year_on <= today and not year_done else
               {"kind": "closed", "text": "Closed " + _nice(closed_on) + (". One-year check-in on " + _nice(year_on) if year_on and not year_done else "")})
    elif close_due and not blocked:
        nxt = {"kind": "close", "text": "Close the engagement: final summary, permission to share the story, one-year check-in"}
    elif not start:
        nxt = {"kind": "setup", "text": "Set the 90-day target and actions" if record.get("verifiedConstraint")
               else "Complete the Diagnostic: confirm the gap that will break first"}
    elif blocked:
        nxt = {"kind": "blocked", "text": "Unblock: " + blocked[0]["title"] + (" (" + blocked[0]["owner"] + ")" if blocked[0]["owner"] else "")}
    elif review90 and review90 <= today and not day90_done:
        nxt = {"kind": "day90", "text": "Hold the 90-day review"}
    elif reassess and reassess <= today and not month6_done and day90_done:
        nxt = {"kind": "month6", "text": "Hold the six-month reassessment: rescore, and check the changes held"}
    elif weekly_due:
        nxt = {"kind": "weekly", "text": "Log this week's 15-minute check-in"}
    else:
        open_actions = sorted([a for a in actions if a["status"] != "done"], key=lambda a: (a["dueDate"] or "9999", a["position"]))
        if open_actions:
            a = open_actions[0]
            nxt = {"kind": "action", "text": a["title"] + (" (" + a["owner"] + ")" if a["owner"] else "") + (", due " + _nice(a["dueDate"]) if a["dueDate"] else "")}
        elif actions and std_done < len(STANDARDIZE_KEYS):
            nxt = {"kind": "standardize", "text": "Confirm the change is now standard practice (closeout checklist)"}
        elif reassess:
            nxt = {"kind": "reassess", "text": "Six-month reassessment on " + _nice(reassess)}
        else:
            nxt = {"kind": "setup", "text": "Add the plan's actions"}
    status = {
        "active": active, "startDate": start, "review90On": review90, "review90Done": day90_done, "reassessOn": reassess,
        "actionsTotal": len(actions), "actionsDone": len(done), "actionsBlocked": len(blocked), "actionsOverdue": len(overdue),
        "lastReviewOn": last_review, "weeklyReviewDue": weekly_due, "reassessDone": month6_done,
        "standardizeDone": std_done, "standardizeTotal": len(STANDARDIZE_KEYS), "nextAction": nxt,
        "closeDue": close_due, "closedOn": closed_on, "yearCheckinOn": year_on, "yearCheckinDone": year_done,
        "yearCheckinDue": bool(closed_on and year_on and year_on <= today and not year_done),
    }
    return {"plan": plan, "actions": actions, "reviews": reviews, "status": status}


def score_comparison(conn, org_id, readiness, start):
    """Before and after: the score at the Diagnostic (the last saved score on
    or before the plan's start date, or the first one ever saved) next to the
    current score, overall and for each dimension. None until there is a
    saved baseline from an earlier day."""
    rows = conn.execute("SELECT overall, dimensions_json, computed_at FROM readiness_scores WHERE org_id=? ORDER BY computed_at ASC", (org_id,)).fetchall()
    if not rows or not readiness:
        return None
    base = None
    if start:
        for r in rows:
            if str(r["computed_at"])[:10] <= start:
                base = r
    if base is None:
        base = rows[0]
    base_day = str(base["computed_at"])[:10]
    if base_day >= _today():
        return None
    try:
        dims = (json.loads(base["dimensions_json"] or "{}") or {}).get("dimensions") or []
    except Exception:
        dims = []
    before = {d.get("name"): d.get("score") for d in dims if isinstance(d, dict)}
    changes = []
    for d in readiness.get("dimensions") or []:
        b = before.get(d["name"])
        if b is None:
            continue
        changes.append({"name": d["name"], "before": round(float(b), 1), "after": round(float(d["score"]), 1), "change": round(float(d["score"]) - float(b), 1)})
    ob = base["overall"]
    return {
        "baselineDate": base_day, "baselineLabel": "At the Diagnostic" if start and base_day <= start else "First score on file",
        "currentDate": _today(),
        "overallBefore": round(float(ob), 1) if ob is not None else None,
        "overallAfter": round(float(readiness.get("overall") or 0), 1),
        "overallChange": round(float(readiness.get("overall") or 0) - float(ob), 1) if ob is not None else None,
        "dimensions": changes,
    }


def _insert_snapshot(conn, org_id, data):
    conn.execute(
        """INSERT INTO financial_snapshots
        (org_id, source, fiscal_year, total_revenue, total_expenses, total_assets,
         net_assets, contributions_revenue, program_revenue,
         conflict_of_interest_policy, whistleblower_policy, document_retention_policy,
         form_990_provided_to_board, governing_body_voting_members, independent_voting_members,
         ingested_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            org_id, data.get("source", "bulk"), data.get("fiscal_year"), data.get("total_revenue"),
            data.get("total_expenses"), data.get("total_assets"), data.get("net_assets"),
            data.get("contributions_revenue"), data.get("program_revenue"),
            data.get("conflict_of_interest_policy"), data.get("whistleblower_policy"),
            data.get("document_retention_policy"), data.get("form_990_provided_to_board"),
            data.get("governing_body_voting_members"), data.get("independent_voting_members"),
            db.now(),
        ),
    )


def sync_to_fios(org_id):
    """Push a linked client's current state to FIOS (background, best effort)."""
    try:
        conn = db.get_conn()
        summary = org_summary(conn, org_id)
        conn.close()
        if summary:
            os_sync.push_diagnostic(summary)
    except Exception as exc:  # noqa: BLE001 - never break the console save
        print(f"sync_to_fios failed for org {org_id}: {exc}")


def check_admin_secret(handler) -> bool:
    """Shared-secret check for practice-internal reporting endpoints (the
    funnel summary), same pattern as check_ingest_secret below. Set
    GRANTPASS_ADMIN_SECRET on the server and pass the same value as the
    X-Admin-Secret header when reading /demo/funnel-summary."""
    expected = os.environ.get("GRANTPASS_ADMIN_SECRET")
    if not expected:
        return False
    provided = handler.headers.get("X-Admin-Secret", "")
    return hmac_compare(provided, expected)

def check_ingest_secret(handler) -> bool:
    """Shared-secret check for the Apps Script -> backend webhook. Separate
    from user Bearer auth: the Form has no logged-in GrantPass user behind
    it, just a script running on a trigger. Set GRANTPASS_INGEST_SECRET on
    the server and give the same value to the Apps Script trigger."""
    expected = os.environ.get("GRANTPASS_INGEST_SECRET")
    if not expected:
        return False
    provided = handler.headers.get("X-Ingest-Secret", "")
    return hmac_compare(provided, expected)

def hmac_compare(a: str, b: str) -> bool:
    import hmac as _hmac
    return _hmac.compare_digest(a or "", b or "")

def score_org(conn, org_id: int) -> dict:
    """Shared scoring logic used by /score and /funders/{id}/rank. Scores
    against the org's own lifecycle stage (BUILD/FUND/SUSTAIN, see
    scoring.STAGE_WEIGHTS) - orgs created before the stage column existed
    read back stage=None, which falls back to FUND, the same default the
    old single-stage rubric always used."""
    org = conn.execute("SELECT * FROM organizations WHERE id=?", (org_id,)).fetchone()
    if not org:
        return None
    stage = org["stage"] if org["stage"] in scoring.STAGE_WEIGHTS else scoring.DEFAULT_STAGE
    snapshot = conn.execute(
        "SELECT * FROM financial_snapshots WHERE org_id=? ORDER BY ingested_at DESC LIMIT 1", (org_id,)
    ).fetchone()
    manual_row = conn.execute(
        "SELECT dimensions_json, evidence_json FROM manual_dimensions WHERE org_id=?", (org_id,)
    ).fetchone()

    manual_dims = {}
    manual_evidence = {}
    if manual_row:
        try:
            manual_dims = json.loads(manual_row["dimensions_json"])
        except Exception:
            manual_dims = {}
        try:
            manual_evidence = json.loads(manual_row["evidence_json"] or "{}")
        except Exception:
            manual_evidence = {}

    fin_score, fin_note = scoring.score_financial_health(dict(snapshot) if snapshot else None)

    # Governance, added 2026-08-29: unlike Financial (always auto-scored,
    # no manual path ever existed for it), Governance has been a manual-entry
    # dimension since day one. So this only takes over from a manual entry
    # when the ingested snapshot actually contains at least one of the six
    # Form 990 Part VI signals - an org with no 990 governance data at all
    # keeps its existing manual score (or the neutral-50 default) exactly as
    # before, rather than being silently reset to neutral by this change.
    GOVERNANCE_990_FIELDS = (
        "conflict_of_interest_policy", "whistleblower_policy", "document_retention_policy",
        "form_990_provided_to_board", "governing_body_voting_members", "independent_voting_members",
    )
    snapshot_dict = dict(snapshot) if snapshot else None
    gov_has_990_data = bool(
        snapshot_dict and any(snapshot_dict.get(k) is not None for k in GOVERNANCE_990_FIELDS)
    )
    gov_score, gov_note = scoring.score_governance_from_990(snapshot_dict if gov_has_990_data else None)

    dims = []
    dim_scores = {"financial": fin_score}
    for d in scoring.rubric_for(stage):
        if d["key"] == "financial":
            sc, note = fin_score, fin_note
            # Financial is the one dimension the vault fills in for free: the
            # deterministic note IS the evidence, sourced straight from
            # ingested filing data rather than someone's say-so.
            evidence = {"note": fin_note, "source": "Filed financial data" if snapshot else None, "auto": True}
        elif d["key"] == "governance" and gov_has_990_data:
            sc, note = gov_score, gov_note
            evidence = {"note": gov_note, "source": "Filed financial data (Form 990, Part VI)", "auto": True}
        elif d["key"] in manual_dims:
            sc, note = manual_dims[d["key"]], "Manually entered / externally scored."
            evidence = manual_evidence.get(d["key"]) or {}
        else:
            sc, note = 50, "No data yet for this dimension — neutral default."
            evidence = {}
        dim_scores[d["key"]] = sc
        dims.append({
            "name": d["name"], "weight": d["weight"], "score": sc,
            "level": scoring.level_for(sc), "note": note,
            "liftTarget": scoring.lift_target(sc),
            "evidence": evidence,
        })

    overall = scoring.compute_overall(dim_scores, stage)
    return {
        "orgId": org_id,
        "orgName": org["name"],
        "stage": stage,
        "overall": overall,
        "status": scoring.status_for(overall),
        "decisionBand": scoring.decision_band_for(overall),
        "hardGate": scoring.hard_gate_check(dim_scores, stage),
        "dimensions": dims,
        "dimensionScores": dim_scores,
        "financialSourced": bool(snapshot),
        "governanceSourced": gov_has_990_data,
        # Steps to the client's next Candid Seal level, part of every
        # diagnostic's 90-day plan (see candid_seal.py).
        "candidSeal": candid_seal.seal_path(org["candid_seal"] if "candid_seal" in org.keys() else ""),
    }

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # quiet; comment out to debug

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length else b""

    def _read_json(self) -> dict:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,Authorization")
        self.end_headers()

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, method):
        path = urlparse(self.path).path
        try:
            if path == "/health":
                return json_response(self, 200, {"ok": True})
            if path == "/scoring-model" and method == "GET":
                return json_response(self, 200, scoring.scoring_model())
            if path == "/auth/register" and method == "POST":
                return self._register()
            if path == "/auth/login" and method == "POST":
                return self._login()
            if path == "/orgs" and method == "GET":
                return self._list_orgs()
            if path == "/orgs" and method == "POST":
                return self._create_org()

            m = re.match(r"^/orgs/(\d+)$", path)
            if m and method == "GET":
                return self._get_org(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/stage$", path)
            if m and method == "POST":
                return self._set_org_stage(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/candid-seal$", path)
            if m and method == "POST":
                return self._set_org_candid_seal(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/diagnostic-record$", path)
            if m and method == "POST":
                return self._set_diagnostic_record(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/plan$", path)
            if m and method == "GET":
                return self._get_plan(int(m.group(1)))
            if m and method == "POST":
                return self._set_plan(int(m.group(1)))
            m = re.match(r"^/orgs/(\d+)/plan/actions$", path)
            if m and method == "POST":
                return self._save_action(int(m.group(1)), None)
            m = re.match(r"^/orgs/(\d+)/plan/actions/(\d+)$", path)
            if m and method == "PUT":
                return self._save_action(int(m.group(1)), int(m.group(2)))
            if m and method == "DELETE":
                return self._delete_plan_row(int(m.group(1)), "plan_actions", int(m.group(2)))
            m = re.match(r"^/orgs/(\d+)/plan/reviews$", path)
            if m and method == "POST":
                return self._add_review(int(m.group(1)))
            m = re.match(r"^/orgs/(\d+)/plan/reviews/(\d+)$", path)
            if m and method == "DELETE":
                return self._delete_plan_row(int(m.group(1)), "plan_reviews", int(m.group(2)))
            m = re.match(r"^/public/portal/([A-Za-z0-9_-]+)/actions/(\d+)$", path)
            if m and method == "POST":
                return self._client_update_action(m.group(1), int(m.group(2)))
            m = re.match(r"^/orgs/(\d+)/survey-link$", path)
            if m and method == "POST":
                return self._survey_link(int(m.group(1)))
            m = re.match(r"^/orgs/(\d+)/perception$", path)
            if m and method == "GET":
                return self._get_perception(int(m.group(1)))
            m = re.match(r"^/orgs/(\d+)/perception/(\d+)$", path)
            if m and method == "DELETE":
                return self._delete_perception(int(m.group(1)), int(m.group(2)))
            m = re.match(r"^/public/survey/([A-Za-z0-9_-]+)$", path)
            if m and method == "GET":
                return self._get_survey(m.group(1))
            if m and method == "POST":
                return self._submit_survey(m.group(1))
            if path == "/orgs/learning-summary" and method == "GET":
                return self._learning_summary()
            if path == "/integration/session" and method == "POST":
                return self._integration_session()
            if path == "/integration/backup" and method == "GET":
                return self._integration_backup()
            if path == "/integration/checkins-due" and method == "GET":
                return self._integration_checkins_due()
            m = re.match(r"^/integration/orgs/(\d+)/reminded$", path)
            if m and method == "POST":
                return self._integration_reminded(int(m.group(1)))
            m = re.match(r"^/integration/orgs/(\d+)/first-pass$", path)
            if m and method == "POST":
                return self._integration_first_pass(int(m.group(1)))
            m = re.match(r"^/integration/orgs/(\d+)/financials$", path)
            if m and method == "POST":
                return self._integration_financials(int(m.group(1)))
            m = re.match(r"^/public/portal/([A-Za-z0-9_-]+)/checkin$", path)
            if m and method == "POST":
                return self._client_checkin(m.group(1))

            if path == "/integration/orgs" and method == "POST":
                return self._integration_link_org()
            if path == "/integration/orgs" and method == "GET":
                return self._integration_list_orgs()

            if path == "/orgs/hidden-problem-rate" and method == "GET":
                return self._hidden_problem_rate()

            m = re.match(r"^/orgs/(\d+)/portal$", path)
            if m and method == "POST":
                return self._set_org_portal(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/ingest-990$", path)
            if m and method == "POST":
                return self._ingest_990(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/ingest-financial-data$", path)
            if m and method == "POST":
                return self._ingest_financial_data(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/financial-snapshot$", path)
            if m and method == "GET":
                return self._get_financial_snapshot(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/first-pass$", path)
            if m and method == "GET":
                return self._get_first_pass(int(m.group(1)))
            if m and method == "POST":
                return self._used_first_pass(int(m.group(1)))
            m = re.match(r"^/orgs/(\d+)/dimensions$", path)
            if m and method == "POST":
                return self._set_dimensions(int(m.group(1)))
            if m and method == "GET":
                return self._get_dimensions(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/growth$", path)
            if m and method == "POST":
                return self._set_growth(int(m.group(1)))
            if m and method == "GET":
                return self._get_growth(int(m.group(1)))
            m = re.match(r"^/orgs/(\d+)/legacy$", path)
            if m and method == "POST":
                return self._set_legacy(int(m.group(1)))
            if m and method == "GET":
                return self._get_legacy(int(m.group(1)))
            m = re.match(r"^/orgs/(\d+)/close$", path)
            if m and method == "GET":
                return self._close_engagement(int(m.group(1)), save=False)
            if m and method == "POST":
                return self._close_engagement(int(m.group(1)), save=True)
            m = re.match(r"^/orgs/(\d+)/milestones$", path)
            if m and method == "POST":
                return self._add_milestone(int(m.group(1)))
            if m and method == "GET":
                return self._get_milestones(int(m.group(1)))
            if path == "/validation" and method == "GET":
                return self._get_validation()
            m = re.match(r"^/orgs/(\d+)/case-study$", path)
            if m and method == "GET":
                return self._get_case_study(int(m.group(1)))
            if path == "/growth/catalog" and method == "GET":
                return json_response(self, 200, {"seats": growth.SEATS, "policies": growth.POLICY_LIST,
                                                 "stages": [{k: v for k, v in s.items() if k not in ("staff", "boardSize")} for s in growth.STAGES]})

            m = re.match(r"^/orgs/(\d+)/score$", path)
            if m and method == "GET":
                return self._get_score(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/score-history$", path)
            if m and method == "GET":
                return self._get_score_history(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/full-report$", path)
            if m and method == "GET":
                return self._get_full_report(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/reports$", path)
            if m and method == "POST":
                return self._add_report(int(m.group(1)))
            if m and method == "GET":
                return self._list_reports(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/outcomes$", path)
            if m and method == "POST":
                return self._add_outcome(int(m.group(1)))
            if m and method == "GET":
                return self._list_outcomes(int(m.group(1)))

            if path == "/export" and method == "GET":
                return self._export_account()

            if path == "/funders" and method == "GET":
                return self._list_funders()
            if path == "/funders" and method == "POST":
                return self._create_funder()

            if path == "/donor-sustainability/ingest" and method == "POST":
                return self._ingest_donor_sustainability()
            if path == "/donor-sustainability" and method == "GET":
                return self._list_donor_sustainability()

            if path == "/demo/score" and method == "POST":
                return self._demo_score()
            if path == "/demo/benchmarks" and method == "GET":
                return self._demo_benchmarks()
            if path == "/demo/lead" and method == "POST":
                return self._demo_lead()
            if path == "/demo/event" and method == "POST":
                return self._demo_event()
            if path == "/demo/funnel-summary" and method == "GET":
                return self._demo_funnel_summary()

            m = re.match(r"^/funders/(\d+)/rank$", path)
            if m and method == "GET":
                return self._rank_for_funder(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/compliance$", path)
            if m and method == "GET":
                return self._list_compliance(int(m.group(1)))
            if m and method == "POST":
                return self._create_compliance(int(m.group(1)))

            m = re.match(r"^/compliance/(\d+)$", path)
            if m and method == "PUT":
                return self._update_compliance(int(m.group(1)))
            if m and method == "DELETE":
                return self._delete_compliance(int(m.group(1)))

            m = re.match(r"^/orgs/(\d+)/share$", path)
            if m and method == "POST":
                return self._create_share_link(int(m.group(1)))

            m = re.match(r"^/public/report/([A-Za-z0-9_-]+)$", path)
            if m and method == "GET":
                return self._get_public_report(m.group(1))

            m = re.match(r"^/orgs/(\d+)/client-link$", path)
            if m and method == "POST":
                return self._create_client_link(int(m.group(1)))

            m = re.match(r"^/public/portal/([A-Za-z0-9_-]+)$", path)
            if m and method == "GET":
                return self._get_public_report(m.group(1), client=True)

            return json_response(self, 404, {"error": "not found"})
        except Exception as e:
            return json_response(self, 500, {"error": str(e)})

    # ---------- auth ----------
    def _register(self):
        data = self._read_json()
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        if not email or len(password) < 8:
            return json_response(self, 400, {"error": "email and password (8+ chars) required"})
        conn = db.get_conn()
        if conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone():
            conn.close()
            return json_response(self, 409, {"error": "email already registered"})
        salt, pwd_hash = auth.hash_password(password)
        cur = conn.execute(
            "INSERT INTO users (email, salt, password_hash, created_at) VALUES (?,?,?,?) RETURNING id",
            (email, salt, pwd_hash, db.now()),
        )
        user_id = cur.fetchone()["id"]
        conn.commit()
        conn.close()
        return json_response(self, 201, {"token": auth.make_token(user_id), "userId": user_id})

    def _login(self):
        data = self._read_json()
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        conn = db.get_conn()
        row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        conn.close()
        if not row or not auth.verify_password(password, row["salt"], row["password_hash"]):
            return json_response(self, 401, {"error": "invalid credentials"})
        return json_response(self, 200, {"token": auth.make_token(row["id"]), "userId": row["id"]})

    # ---------- orgs ----------
    def _create_org(self):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        if not data.get("name"):
            return json_response(self, 400, {"error": "name required"})
        stage = (data.get("stage") or scoring.DEFAULT_STAGE).strip().upper()
        if stage not in scoring.STAGE_WEIGHTS:
            stage = scoring.DEFAULT_STAGE
        conn = db.get_conn()
        cur = conn.execute(
            "INSERT INTO organizations (user_id, name, ein, description, stage, created_at) VALUES (?,?,?,?,?,?) RETURNING id",
            (user_id, data["name"], data.get("ein"), data.get("description"), stage, db.now()),
        )
        org_id = cur.fetchone()["id"]
        conn.commit()
        conn.close()
        return json_response(self, 201, {"id": org_id, "name": data["name"], "stage": stage})

    def _list_orgs(self):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        rows = conn.execute(
            "SELECT id, name, ein, description, stage, candid_seal, next_session_at, next_session_note, documents_url, diagnostic_record, external_ref, self_scores, client_contact_name, client_contact_email, reminders_on, created_at FROM organizations WHERE user_id=?", (user_id,)
        ).fetchall()
        conn.close()
        return json_response(self, 200, {"organizations": [dict(r) for r in rows]})

    def _get_org(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        row = conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        conn.close()
        if not row:
            return json_response(self, 404, {"error": "not found"})
        return json_response(self, 200, dict(row))

    def _set_org_stage(self, org_id):
        """Body: {"stage": "BUILD"|"FUND"|"SUSTAIN"}. Orgs move through the
        lifecycle over time, so changing stage is a separate, deliberately
        small endpoint from org creation - existing financial data and
        manual dimension inputs carry over unchanged; only which rubric
        weights/hard gates they're scored against changes."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        stage = (data.get("stage") or "").strip().upper()
        if stage not in scoring.STAGE_WEIGHTS:
            return json_response(self, 400, {"error": f"stage must be one of {sorted(scoring.STAGE_WEIGHTS)}"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute("UPDATE organizations SET stage=? WHERE id=?", (stage, org_id))
        conn.commit()
        conn.close()
        return json_response(self, 200, {"id": org_id, "stage": stage})

    def _set_org_candid_seal(self, org_id):
        """Body: {"level": "bronze"|"silver"|"gold"|"platinum"|""}. The
        Candid Seal the client holds now; the score's candidSeal block then
        lists the next level's requirements for the 90-day plan."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        raw = (data.get("level") or "").strip().lower()
        level = candid_seal.normalize(raw)
        if raw and not level:
            return json_response(self, 400, {"error": f"level must be one of {candid_seal.LEVELS} or empty"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute("UPDATE organizations SET candid_seal=? WHERE id=?", (level, org_id))
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"id": org_id, "candidSeal": level})

    TRIGGERS = ("expansion", "funder", "founder", "strain", "transition", "checkup")

    def _integration_link_org(self):
        """FIOS calls this when a deal reaches the Diagnostic stage. Body:
        {externalRef, name, stage, trigger, presentingProblem, selfScores}.
        Creates the client, or finds the one already linked to that deal,
        fills only what is still empty, and returns its portal token."""
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        data = self._read_json()
        ref = str(data.get("externalRef") or "").strip()[:80]
        name = str(data.get("name") or "").strip()[:200]
        if not ref or not name:
            return json_response(self, 400, {"error": "externalRef and name required"})
        stage = str(data.get("stage") or "").strip().upper()
        stage = stage if stage in scoring.STAGE_WEIGHTS else scoring.DEFAULT_STAGE
        self_scores = {}
        for k, v in (data.get("selfScores") or {}).items():
            if isinstance(v, (int, float)) and k in ("strategy", "program", "revenue", "leadership", "operations", "partnerships", "governance"):
                self_scores[k] = max(0, min(100, round(float(v))))
        conn = db.get_conn()
        org = conn.execute("SELECT * FROM organizations WHERE external_ref=? AND user_id=?", (ref, user_id)).fetchone()
        adopt = str(data.get("adoptRef") or "").strip()[:80]
        if not org and adopt:
            # A market-scan demo for the same organization becomes the client
            # record, so its public data and any work on it carry over.
            prev = conn.execute("SELECT * FROM organizations WHERE external_ref=? AND user_id=?", (adopt, user_id)).fetchone()
            if prev:
                conn.execute("UPDATE organizations SET external_ref=? WHERE id=?", (ref, prev["id"]))
                org = conn.execute("SELECT * FROM organizations WHERE id=?", (prev["id"],)).fetchone()
        ein = re.sub(r"[^0-9]", "", str(data.get("ein") or ""))[:9]
        created = False
        if not org:
            cur = conn.execute(
                "INSERT INTO organizations (user_id, name, stage, external_ref, created_at) VALUES (?,?,?,?,?) RETURNING id",
                (user_id, name, stage, ref, db.now()),
            )
            org_id = cur.fetchone()["id"]
            created = True
            org = conn.execute("SELECT * FROM organizations WHERE id=?", (org_id,)).fetchone()
        org_id = org["id"]
        try:
            record = json.loads(org["diagnostic_record"] or "{}") or {}
        except Exception:
            record = {}
        trig = data.get("trigger")
        if not record.get("trigger") and trig in self.TRIGGERS:
            record["trigger"] = trig
        if not record.get("presentingProblem") and data.get("presentingProblem"):
            record["presentingProblem"] = str(data["presentingProblem"]).strip()[:1000]
        updates = {"diagnostic_record": json.dumps(record)}
        if ein and not (org["ein"] or ""):
            updates["ein"] = ein
        if self_scores and not (org["self_scores"] or ""):
            updates["self_scores"] = json.dumps(self_scores)
        token = org["client_token"]
        if not token:
            token = secrets.token_urlsafe(18)
            updates["client_token"] = token
        conn.execute(
            "UPDATE organizations SET " + ", ".join(f"{k}=?" for k in updates) + " WHERE id=?",
            (*updates.values(), org_id),
        )
        conn.commit()
        conn.close()
        return json_response(self, 201 if created else 200, {"orgId": org_id, "clientToken": token, "created": created})

    def _integration_list_orgs(self):
        """For the daily reconciliation: every client with its FIOS link."""
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        conn = db.get_conn()
        rows = conn.execute(
            "SELECT id, name, external_ref, diagnostic_record, improvement_plan, created_at FROM organizations WHERE user_id=? ORDER BY id", (user_id,)
        ).fetchall()
        who = conn.execute("SELECT email FROM users WHERE id=?", (user_id,)).fetchone()
        conn.close()
        out = []
        for r in rows:
            try:
                rec = json.loads(r["diagnostic_record"] or "{}") or {}
            except Exception:
                rec = {}
            co = rec.get("closeout") or {}
            plan = _json(r["improvement_plan"], {})
            start = plan.get("startDate") or ""
            out.append({"orgId": r["id"], "name": r["name"], "externalRef": r["external_ref"] or "",
                        "differs": rec.get("differs"),
                        "reassessOn": co.get("reassessOn") or (_add_days(start, 182) if start else ""),
                        "review90On": _add_days(start, 90) if start else "", "createdAt": r["created_at"]})
        return json_response(self, 200, {"organizations": out, "actingAs": who["email"] if who else ""})

    def _set_diagnostic_record(self, org_id):
        """Body: {trigger, presentingProblem, verifiedConstraint, nextInLine,
        differs: true|false|null, closeout: {changes, evidence, risks, owner,
        reassessOn, callAgain}}. Stored whole; the client portal shows it."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        clip = lambda v, n: str(v or "").strip()[:n]
        co = data.get("closeout") or {}
        reassess = clip(co.get("reassessOn"), 10)
        if reassess and not re.match(r"^\d{4}-\d{2}-\d{2}$", reassess):
            return json_response(self, 400, {"error": "reassessOn must be YYYY-MM-DD"})
        record = {
            "trigger": data.get("trigger") if data.get("trigger") in self.TRIGGERS else "",
            "presentingProblem": clip(data.get("presentingProblem"), 1000),
            "verifiedConstraint": clip(data.get("verifiedConstraint"), 1000),
            "nextInLine": clip(data.get("nextInLine"), 500),
            # Context at intake: the decision this Diagnostic serves.
            "decisionAtStake": clip(data.get("decisionAtStake"), 500),
            "decisionDate": clip(data.get("decisionDate"), 10) if re.match(r"^\d{4}-\d{2}-\d{2}$", str(data.get("decisionDate") or "")) else "",
            "mission": clip(data.get("mission"), 600),
            "peopleServed": clip(data.get("peopleServed"), 400),
            "desiredResult": clip(data.get("desiredResult"), 600),
            "differs": data.get("differs") if isinstance(data.get("differs"), bool) else None,
            "closeout": {
                "changes": clip(co.get("changes"), 2000),
                "evidence": clip(co.get("evidence"), 2000),
                "risks": clip(co.get("risks"), 2000),
                "owner": clip(co.get("owner"), 200),
                "reassessOn": reassess,
                "callAgain": clip(co.get("callAgain"), 1000),
                # Is the change now how the organization works?
                "standardize": {k: (co.get("standardize") or {}).get(k) is True for k in STANDARDIZE_KEYS},
                # Results at four levels: what was done, what people can now
                # do, what changed in the organization, what changed for the
                # people it serves.
                "results": {k: clip((co.get("results") or {}).get(k), 1000) for k in ("activity", "capability", "institutional", "mission")},
            },
        }
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute("UPDATE organizations SET diagnostic_record=? WHERE id=?", (json.dumps(record), org_id))
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"id": org_id, "record": record})

    # ---------- 90-Day Improvement Plan ----------
    def _owned_org(self, conn, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return None, json_response(self, 401, {"error": "auth required"})
        org = conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            return None, json_response(self, 404, {"error": "org not found"})
        return org, None

    def _plan_response(self, conn, org_id, status=200):
        org = conn.execute("SELECT * FROM organizations WHERE id=?", (org_id,)).fetchone()
        bundle = plan_bundle(conn, org)
        conn.close()
        return json_response(self, status, bundle)

    def _get_plan(self, org_id):
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        return self._plan_response(conn, org_id)

    def _set_plan(self, org_id):
        """Body: {target, baseline, dimension, startDate YYYY-MM-DD,
        leadingSigns, reviewDay, status: active|closed}."""
        data = self._read_json()
        clip = lambda v, n: str(v or "").strip()[:n]
        start = clip(data.get("startDate"), 10)
        if start and not re.match(r"^\d{4}-\d{2}-\d{2}$", start):
            return json_response(self, 400, {"error": "startDate must be YYYY-MM-DD"})
        plan = {
            "target": clip(data.get("target"), 1000),
            "baseline": clip(data.get("baseline"), 1000),
            "dimension": clip(data.get("dimension"), 80),
            "startDate": start,
            "leadingSigns": clip(data.get("leadingSigns"), 1000),
            "reviewDay": clip(data.get("reviewDay"), 20),
            "status": "closed" if data.get("status") == "closed" else "active",
        }
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        conn.execute("UPDATE organizations SET improvement_plan=? WHERE id=?", (json.dumps(plan), org_id))
        conn.commit()
        sync_to_fios(org_id)
        return self._plan_response(conn, org_id)

    def _action_fields(self, data):
        clip = lambda v, n: str(v or "").strip()[:n]
        due = clip(data.get("dueDate"), 10)
        if due and not re.match(r"^\d{4}-\d{2}-\d{2}$", due):
            raise ValueError("dueDate must be YYYY-MM-DD")
        status = data.get("status") if data.get("status") in ACTION_STATUSES else "not_started"
        return {"title": clip(data.get("title"), 300), "owner": clip(data.get("owner"), 120), "due_date": due,
                "done_evidence": clip(data.get("doneEvidence"), 600), "status": status, "note": clip(data.get("note"), 600),
                "position": int(data.get("position") or 0)}

    def _save_action(self, org_id, action_id):
        data = self._read_json()
        try:
            f = self._action_fields(data)
        except ValueError as e:
            return json_response(self, 400, {"error": str(e)})
        if not f["title"]:
            return json_response(self, 400, {"error": "title required"})
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        now = db.now()
        completed = now if f["status"] == "done" else None
        if action_id is None:
            conn.execute(
                "INSERT INTO plan_actions (org_id, title, owner, due_date, done_evidence, status, note, position, updated_by, created_at, updated_at, completed_at) "
                "VALUES (?,?,?,?,?,?,?,?,'consultant',?,?,?)",
                (org_id, f["title"], f["owner"], f["due_date"], f["done_evidence"], f["status"], f["note"], f["position"], now, now, completed))
        else:
            prev = conn.execute("SELECT completed_at FROM plan_actions WHERE id=? AND org_id=?", (action_id, org_id)).fetchone()
            if not prev:
                conn.close()
                return json_response(self, 404, {"error": "action not found"})
            conn.execute(
                "UPDATE plan_actions SET title=?, owner=?, due_date=?, done_evidence=?, status=?, note=?, position=?, updated_by='consultant', updated_at=?, completed_at=? WHERE id=?",
                (f["title"], f["owner"], f["due_date"], f["done_evidence"], f["status"], f["note"], f["position"], now,
                 (prev["completed_at"] or now) if f["status"] == "done" else None, action_id))
        conn.commit()
        sync_to_fios(org_id)
        return self._plan_response(conn, org_id)

    def _review_fields(self, data, by_whom):
        clip = lambda v, n: str(v or "").strip()[:n]
        when = clip(data.get("reviewDate"), 10) or _today()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", when):
            raise ValueError("reviewDate must be YYYY-MM-DD")
        kind = data.get("kind") if data.get("kind") in REVIEW_KINDS else "weekly"
        if by_whom == "client":
            kind = "weekly"
        holds = data.get("diagnosisHolds")
        held_in = data.get("held") if isinstance(data.get("held"), dict) else {}
        self._held = json.dumps({k: held_in.get(k) for k in STANDARDIZE_KEYS if isinstance(held_in.get(k), bool)}) if kind == "month6" else ""
        return (kind, when, clip(data.get("completed"), 1500), clip(data.get("blocked"), 1500), clip(data.get("evidenceAdded"), 1500),
                clip(data.get("decisionNeeded"), 1000), clip(data.get("nextSteps"), 1500),
                data.get("signsMoving") if data.get("signsMoving") in SIGNS else "",
                holds if isinstance(holds, bool) else None, clip(data.get("planChange"), 1500), by_whom, db.now())

    def _insert_review(self, conn, org_id, vals):
        conn.execute(
            "INSERT INTO plan_reviews (org_id, kind, review_date, completed, blocked, evidence_added, decision_needed, next_steps, signs_moving, diagnosis_holds, plan_change, by_whom, created_at, held) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (org_id,) + vals + (getattr(self, "_held", "") or "",))

    def _add_review(self, org_id):
        data = self._read_json()
        try:
            vals = self._review_fields(data, "consultant")
        except ValueError as e:
            return json_response(self, 400, {"error": str(e)})
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        self._insert_review(conn, org_id, vals)
        conn.commit()
        sync_to_fios(org_id)
        return self._plan_response(conn, org_id)

    def _delete_plan_row(self, org_id, table, row_id):
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        conn.execute(f"DELETE FROM {table} WHERE id=? AND org_id=?", (row_id, org_id))
        conn.commit()
        sync_to_fios(org_id)
        return self._plan_response(conn, org_id)

    def _client_org(self, conn, token):
        return conn.execute("SELECT * FROM organizations WHERE client_token=?", (token,)).fetchone()

    def _client_update_action(self, token, action_id):
        """From the client portal: change an action's status and add a note.
        Clients can't rename, reassign, or delete actions."""
        data = self._read_json()
        status = data.get("status")
        if status not in ACTION_STATUSES:
            return json_response(self, 400, {"error": "status must be one of " + ", ".join(ACTION_STATUSES)})
        note = str(data.get("note") or "").strip()[:600]
        conn = db.get_conn()
        org = self._client_org(conn, token)
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "not found"})
        prev = conn.execute("SELECT completed_at, note FROM plan_actions WHERE id=? AND org_id=?", (action_id, org["id"])).fetchone()
        if not prev:
            conn.close()
            return json_response(self, 404, {"error": "action not found"})
        now = db.now()
        conn.execute(
            "UPDATE plan_actions SET status=?, note=?, updated_by='client', updated_at=?, completed_at=? WHERE id=?",
            (status, note if "note" in data else (prev["note"] or ""), now,
             (prev["completed_at"] or now) if status == "done" else None, action_id))
        conn.commit()
        sync_to_fios(org["id"])
        bundle = plan_bundle(conn, org)
        conn.close()
        return json_response(self, 200, bundle)

    def _client_checkin(self, token):
        """From the client portal: the weekly 15-minute check-in."""
        data = self._read_json()
        try:
            vals = self._review_fields(data, "client")
        except ValueError as e:
            return json_response(self, 400, {"error": str(e)})
        if not any(vals[2:7]):
            return json_response(self, 400, {"error": "add at least one answer"})
        conn = db.get_conn()
        org = self._client_org(conn, token)
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "not found"})
        self._insert_review(conn, org["id"], vals)
        conn.commit()
        sync_to_fios(org["id"])
        bundle = plan_bundle(conn, org)
        conn.close()
        return json_response(self, 201, bundle)

    # ---------- several perspectives ----------
    def _survey_link(self, org_id):
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        token = org["survey_token"] or secrets.token_urlsafe(18)
        if not org["survey_token"]:
            conn.execute("UPDATE organizations SET survey_token=? WHERE id=?", (token, org_id))
            conn.commit()
        conn.close()
        return json_response(self, 200, {"token": token})

    def _get_perception(self, org_id):
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        out = perception_summary(conn, org_id)
        out["surveyToken"] = org["survey_token"] or ""
        conn.close()
        return json_response(self, 200, out)

    def _delete_perception(self, org_id, rid):
        conn = db.get_conn()
        org, err = self._owned_org(conn, org_id)
        if err:
            conn.close()
            return err
        conn.execute("DELETE FROM perception_responses WHERE id=? AND org_id=?", (rid, org_id))
        conn.commit()
        out = perception_summary(conn, org_id)
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, out)

    def _get_survey(self, token):
        conn = db.get_conn()
        org = conn.execute("SELECT id, name FROM organizations WHERE survey_token=?", (token,)).fetchone()
        conn.close()
        if not org:
            return json_response(self, 404, {"error": "not found"})
        return json_response(self, 200, {"orgName": org["name"], "items": SURVEY_ITEMS, "roles": list(SURVEY_ROLES)})

    def _submit_survey(self, token):
        data = self._read_json()
        answers_in = data.get("answers") if isinstance(data.get("answers"), dict) else {}
        answers = {}
        for it in SURVEY_ITEMS:
            v = answers_in.get(it["id"])
            if isinstance(v, int) and 1 <= v <= 5:
                answers[it["id"]] = v
        if len(answers) < 14:
            return json_response(self, 400, {"error": "please answer at least two questions in each area"})
        dims = {}
        for k in SITE_DIM_KEYS:
            vals = [(answers[it["id"]] - 1) * 25 for it in SURVEY_ITEMS if it["dim"] == k and it["id"] in answers]
            if vals:
                dims[k] = round(sum(vals) / len(vals))
        role = data.get("role") if data.get("role") in SURVEY_ROLES else "other"
        name = str(data.get("name") or "").strip()[:120]
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE survey_token=?", (token,)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "not found"})
        conn.execute("INSERT INTO perception_responses (org_id, role, name, answers, dim_scores, created_at) VALUES (?,?,?,?,?,?)",
                     (org["id"], role, name, json.dumps(answers), json.dumps(dims), db.now()))
        conn.commit()
        conn.close()
        sync_to_fios(org["id"])
        return json_response(self, 201, {"ok": True})

    # ---------- what worked, across clients ----------
    def _learning_summary(self):
        """Across this consultant's clients: how plans ran and what moved.
        The raw material for the toolkits and the yearly 'what worked'
        summary; small numbers are shown as counts, not rates."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        orgs = conn.execute("SELECT * FROM organizations WHERE user_id=?", (user_id,)).fetchall()
        plans = []
        totals = {"actions": 0, "done": 0, "doneOnTime": 0, "blocked": 0, "weekly": 0, "monthly": 0, "day90": 0, "month6": 0}
        std = {k: 0 for k in STANDARDIZE_KEYS}
        held = {k: [0, 0] for k in STANDARDIZE_KEYS}
        by_dim = {}
        known = differed = closeouts = 0
        for org in orgs:
            b = plan_bundle(conn, org)
            plan = b["plan"]
            rec = _json(org["diagnostic_record"], {})
            if isinstance(rec.get("differs"), bool):
                known += 1
                differed += 1 if rec["differs"] else 0
            co = rec.get("closeout") or {}
            s = co.get("standardize") or {}
            if any(s.get(k) is True for k in STANDARDIZE_KEYS):
                closeouts += 1
                for k in STANDARDIZE_KEYS:
                    std[k] += 1 if s.get(k) is True else 0
            if not plan.get("startDate"):
                continue
            acts = b["actions"]
            totals["actions"] += len(acts)
            for a in acts:
                if a["status"] == "done":
                    totals["done"] += 1
                    if a["dueDate"] and a["completedAt"] and a["completedAt"][:10] <= a["dueDate"]:
                        totals["doneOnTime"] += 1
                if a["status"] == "blocked":
                    totals["blocked"] += 1
            for r in b["reviews"]:
                totals[r["kind"]] = totals.get(r["kind"], 0) + 1
                if r["kind"] == "month6":
                    for k, v in (r.get("held") or {}).items():
                        if k in held and isinstance(v, bool):
                            held[k][1] += 1
                            held[k][0] += 1 if v else 0
            # score movement on the plan's dimension, first saved score vs latest
            dim = plan.get("dimension") or ""
            hist = conn.execute("SELECT dimensions_json, computed_at FROM readiness_scores WHERE org_id=? ORDER BY computed_at", (org["id"],)).fetchall()
            def dscore(row):
                d = _json(row["dimensions_json"], []) if row else []
                if isinstance(d, dict):
                    d = d.get("dimensions") or []
                for x in d if isinstance(d, list) else []:
                    if isinstance(x, dict) and (x.get("key") == dim or DIM_KEY_BY_NAME.get(x.get("name")) == dim):
                        return x.get("score")
                return None
            first = dscore(hist[0]) if hist else None
            last = dscore(hist[-1]) if len(hist) > 1 else None
            change = round(last - first, 1) if isinstance(first, (int, float)) and isinstance(last, (int, float)) else None
            if dim:
                d = by_dim.setdefault(dim, {"plans": 0, "changes": []})
                d["plans"] += 1
                if change is not None:
                    d["changes"].append(change)
            plans.append({"orgId": org["id"], "name": org["name"], "dimension": dim, "target": plan.get("target", ""),
                          "actions": len(acts), "done": sum(1 for a in acts if a["status"] == "done"),
                          "reviews": len(b["reviews"]), "scoreChange": change, "status": b["status"]["nextAction"]})
        conn.close()
        dims_out = {k: {"plans": v["plans"], "measured": len(v["changes"]),
                        "avgChange": round(sum(v["changes"]) / len(v["changes"]), 1) if v["changes"] else None} for k, v in by_dim.items()}
        return json_response(self, 200, {
            "plans": plans, "totals": totals, "byDimension": dims_out,
            "standardPractice": {"closeouts": closeouts, "counts": std},
            "heldAtSixMonths": {k: {"held": v[0], "checked": v[1]} for k, v in held.items()},
            "hiddenProblem": {"known": known, "differed": differed},
        })

    # ---------- reminders and demo data, for the other systems ----------
    def _integration_session(self):
        """One sign-in: the operations app (signed in, owner or staff) asks
        for a console session for the integration user and hands it to the
        browser. Short-lived (12 hours); the console keeps it like a normal
        login. Only service-to-service, never from a browser directly."""
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        conn = db.get_conn()
        row = conn.execute("SELECT email FROM users WHERE id=?", (user_id,)).fetchone()
        conn.close()
        return json_response(self, 200, {"token": auth.make_token(user_id, ttl_seconds=12 * 3600), "email": row["email"] if row else "", "userId": user_id})

    def _integration_backup(self):
        """Full export of every table for the nightly backup the operations
        app collects. Read-only. Rows as plain JSON; restore with
        scripts/restore_backup.py."""
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        conn = db.get_conn()
        tables = db.list_tables(conn)
        out = {"app": "institutionalos", "exportedAt": db.now(), "tables": {}}
        for t in tables:
            rows = conn.execute(f'SELECT * FROM "{t}"').fetchall()
            out["tables"][t] = [dict(r) for r in rows]
        conn.close()
        return json_response(self, 200, out)

    def _integration_checkins_due(self):
        """For the website backend's daily reminder run: clients whose weekly
        check-in is due, who have a contact email and reminders on, and who
        haven't been reminded in the last 6 days."""
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        conn = db.get_conn()
        orgs = conn.execute("SELECT * FROM organizations WHERE user_id=? AND client_contact_email <> '' AND reminders_on IS NOT FALSE AND client_token IS NOT NULL", (user_id,)).fetchall()
        cutoff = _add_days(_today(), -6)
        out = []
        for org in orgs:
            if org["last_reminded_at"] and org["last_reminded_at"][:10] > cutoff:
                continue
            b = plan_bundle(conn, org)
            st = b["status"]
            if not st["weeklyReviewDue"]:
                continue
            day = (b["plan"].get("reviewDay") or "").strip()
            if day and datetime.date.today().strftime("%A") != day and org["last_reminded_at"]:
                continue  # wait for their check-in day, except for a first reminder
            out.append({"orgId": org["id"], "name": org["name"], "contactName": org["client_contact_name"] or "",
                        "email": org["client_contact_email"], "clientToken": org["client_token"],
                        "nextAction": st["nextAction"]["text"], "lastReviewOn": st["lastReviewOn"],
                        "actionsDone": st["actionsDone"], "actionsTotal": st["actionsTotal"], "target": b["plan"].get("target", "")})
        conn.close()
        return json_response(self, 200, {"due": out})

    def _integration_reminded(self, org_id):
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        conn = db.get_conn()
        conn.execute("UPDATE organizations SET last_reminded_at=? WHERE id=? AND user_id=?", (db.now(), org_id, user_id))
        conn.commit()
        conn.close()
        return json_response(self, 200, {"ok": True})

    def _integration_financials(self, org_id):
        """Load public Form 990 figures for a client (or a market-scan demo)
        from FIOS, same fields as /ingest-financial-data."""
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        data = self._read_json()
        conn = db.get_conn()
        if not conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone():
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        _insert_snapshot(conn, org_id, data)
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"ok": True})

    FIRST_PASS_KEYS = {"strategy", "program", "financial", "leadership", "operations", "partnerships", "governance"}

    def _clean_first_pass(self, data):
        def txt(v, n):
            return str(v or "")[:n]
        areas = []
        for a in (data.get("areas") or [])[:7]:
            key = "financial" if a.get("key") == "revenue" else a.get("key")
            if key not in self.FIRST_PASS_KEYS:
                continue
            try:
                score = max(0, min(100, float(a.get("score"))))
            except (TypeError, ValueError):
                continue
            areas.append({"key": key, "score": score, "confidence": txt(a.get("confidence"), 20),
                          "evidence": [txt(e, 400) for e in (a.get("evidence") or [])[:6]],
                          "missing": txt(a.get("missing"), 400)})
        c = data.get("constraint") or {}
        gap = {"area": "financial" if c.get("area") == "revenue" else txt(c.get("area"), 40), "name": txt(c.get("name"), 120),
               "why": txt(c.get("why"), 1500), "confidence": txt(c.get("confidence"), 20)}
        plan = [{"action": txt(p.get("action"), 300), "owner": txt(p.get("owner"), 120),
                 "week": int(p.get("week") or 0) if str(p.get("week") or "0").isdigit() else 0,
                 "evidence": txt(p.get("evidence"), 300)} for p in (data.get("plan") or [])[:8] if p.get("action")]
        return {"areas": areas, "gap": gap, "memo": txt(data.get("memo"), 8000), "plan": plan,
                "questions": [txt(q, 300) for q in (data.get("questions") or [])[:8]],
                "sources": [txt(d, 120) for d in (data.get("docs") or [])[:20]], "madeAt": txt(data.get("at"), 40)}

    def _integration_first_pass(self, org_id):
        """FIOS sends its AI first pass here. Stored as an unverified draft;
        nothing is scored or shown to the client until the consultant uses it."""
        user_id = get_integration_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "integration key required"})
        payload = self._clean_first_pass(self._read_json())
        if not payload["areas"] and not payload["plan"]:
            return json_response(self, 400, {"error": "the first pass has no scores or plan"})
        conn = db.get_conn()
        if not conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone():
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute("INSERT INTO first_pass (org_id, payload_json, received_at, used_at) VALUES (?,?,?,'') "
                     "ON CONFLICT(org_id) DO UPDATE SET payload_json=excluded.payload_json, received_at=excluded.received_at, used_at=''",
                     (org_id, json.dumps(payload), db.now()))
        conn.commit()
        conn.close()
        return json_response(self, 200, {"ok": True, "areas": len(payload["areas"]), "actions": len(payload["plan"])})

    def _get_first_pass(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        if not conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone():
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        row = conn.execute("SELECT payload_json, received_at, used_at FROM first_pass WHERE org_id=?", (org_id,)).fetchone()
        conn.close()
        if not row:
            return json_response(self, 200, {"firstPass": None})
        return json_response(self, 200, {"firstPass": json.loads(row["payload_json"]), "receivedAt": row["received_at"], "usedAt": row["used_at"] or ""})

    def _used_first_pass(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        if not conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone():
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute("UPDATE first_pass SET used_at=? WHERE org_id=?", (db.now(), org_id))
        conn.commit()
        conn.close()
        return json_response(self, 200, {"ok": True})

    def _hidden_problem_rate(self):
        """Across this consultant's organizations: how often the verified
        constraint differed from the presenting problem, among records
        where that is known."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        rows = conn.execute("SELECT diagnostic_record FROM organizations WHERE user_id=?", (user_id,)).fetchall()
        conn.close()
        known = differed = 0
        for r in rows:
            try:
                rec = json.loads(r["diagnostic_record"] or "{}")
            except Exception:
                continue
            if isinstance(rec.get("differs"), bool):
                known += 1
                differed += 1 if rec["differs"] else 0
        return json_response(self, 200, {"known": known, "differed": differed,
                                         "rate": round(100 * differed / known) if known else None})

    def _set_org_portal(self, org_id):
        """Body: {"nextSessionAt": "YYYY-MM-DDTHH:MM" or "", "nextSessionNote":
        str, "documentsUrl": "https://..." or ""}. What the client portal
        (report.html) shows under "Next session" and "Your documents"."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        when = (data.get("nextSessionAt") or "").strip()[:16]
        if when and not re.match(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$", when):
            return json_response(self, 400, {"error": "nextSessionAt must be YYYY-MM-DD or YYYY-MM-DDTHH:MM"})
        note = (data.get("nextSessionNote") or "").strip()[:300]
        docs = (data.get("documentsUrl") or "").strip()[:500]
        contact_name = (data.get("clientContactName") or "").strip()[:120]
        contact_email = (data.get("clientContactEmail") or "").strip()[:200]
        if contact_email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", contact_email):
            return json_response(self, 400, {"error": "client contact email is not valid"})
        reminders_on = data.get("remindersOn") is not False
        if docs and not docs.lower().startswith("https://"):
            return json_response(self, 400, {"error": "documentsUrl must start with https://"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute(
            "UPDATE organizations SET next_session_at=?, next_session_note=?, documents_url=?, client_contact_name=?, client_contact_email=?, reminders_on=? WHERE id=?",
            (when, note, docs, contact_name, contact_email, reminders_on, org_id),
        )
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"id": org_id, "nextSessionAt": when, "nextSessionNote": note, "documentsUrl": docs,
                                         "clientContactName": contact_name, "clientContactEmail": contact_email, "remindersOn": reminders_on})

    def _ingest_990(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        body = self._read_body()
        try:
            parsed = parsing.parse_990_xml(body)
        except Exception as e:
            return json_response(self, 400, {"error": f"could not parse XML: {e}"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute(
            """INSERT INTO financial_snapshots
            (org_id, source, fiscal_year, total_revenue, total_expenses, total_assets,
             net_assets, contributions_revenue, program_revenue,
             conflict_of_interest_policy, whistleblower_policy, document_retention_policy,
             form_990_provided_to_board, governing_body_voting_members, independent_voting_members,
             ingested_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                org_id, "990", parsed.get("tax_year"), parsed.get("total_revenue"), parsed.get("total_expenses"),
                parsed.get("total_assets"), parsed.get("net_assets"), parsed.get("contributions_revenue"),
                parsed.get("program_revenue"),
                parsed.get("conflict_of_interest_policy"), parsed.get("whistleblower_policy"),
                parsed.get("document_retention_policy"), parsed.get("form_990_provided_to_board"),
                parsed.get("governing_body_voting_members"), parsed.get("independent_voting_members"),
                db.now(),
            ),
        )
        conn.commit()
        conn.close()
        return json_response(self, 200, {"ingested": parsed})

    def _get_financial_snapshot(self, org_id):
        """Returns the latest ingested financial snapshot for an org, or
        {"snapshot": null} if none has been ingested yet. Read-side
        counterpart to /ingest-990 and /ingest-financial-data - added
        specifically so export_to_excel.py (and anything else) can read back
        what was ingested instead of only being able to write it."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        snap = conn.execute(
            "SELECT * FROM financial_snapshots WHERE org_id=? ORDER BY ingested_at DESC LIMIT 1", (org_id,)
        ).fetchone()
        conn.close()
        return json_response(self, 200, {"snapshot": dict(snap) if snap else None})

    def _ingest_financial_data(self, org_id):
        """Accepts pre-parsed financial data as JSON - the same shape
        fetch_990.py / bulk_ingest.py produce from ProPublica's API - instead
        of raw 990 XML bytes like /ingest-990. Writes to the same
        financial_snapshots table so scoring treats both sources identically;
        the 'source' field on the row records where it actually came from."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        _insert_snapshot(conn, org_id, data)
        conn.commit()
        conn.close()
        return json_response(self, 200, {"saved": data})

    def _set_dimensions(self, org_id):
        """Manual (or future LLM-sourced) scores for the 6 non-financial FUND
        dimensions, each backed by the evidence that justifies picking that
        score rather than the score standing alone. Body:
        {"scores": {"strategy": 70, "program": 55, "leadership": 75,
                     "operations": 90, "partnerships": 60, "governance": 80},
         "evidence": {"strategy": {"note": "Board-approved 3-year plan,
                       adopted March 2025", "source": "https://drive.google.com/..."},
                      ...}}
        evidence is optional per dimension and per field - a missing key just
        means no evidence is on file yet for that dimension. Also accepts the
        old flat body shape ({"strategy": 70, ...}, no evidence) for
        backward compatibility."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        scores = data.get("scores") if isinstance(data.get("scores"), dict) else data
        evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else {}
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute(
            "INSERT INTO manual_dimensions (org_id, dimensions_json, evidence_json, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(org_id) DO UPDATE SET dimensions_json=excluded.dimensions_json, "
            "evidence_json=excluded.evidence_json, updated_at=excluded.updated_at",
            (org_id, json.dumps(scores), json.dumps(evidence), db.now()),
        )
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"saved": scores, "evidence": evidence})

    def _get_dimensions(self, org_id):
        """Read-side counterpart to POST /dimensions: this org's last saved
        manual scores and evidence, so the Console can prefill the form and
        the Evidence Vault view instead of always resetting to the rubric's
        default option with nothing behind it."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        row = conn.execute(
            "SELECT dimensions_json, evidence_json, updated_at FROM manual_dimensions WHERE org_id=?",
            (org_id,),
        ).fetchone()
        conn.close()
        if not row:
            return json_response(self, 200, {"scores": {}, "evidence": {}, "updatedAt": None})
        try:
            scores = json.loads(row["dimensions_json"] or "{}")
        except Exception:
            scores = {}
        try:
            evidence = json.loads(row["evidence_json"] or "{}")
        except Exception:
            evidence = {}
        return json_response(self, 200, {"scores": scores, "evidence": evidence, "updatedAt": row["updated_at"]})

    GROWTH_KEYS = {
        "budget", "staff_fte", "reserve_months", "personnel_share", "largest_source_share",
        "contributed_actual", "contributed_goal", "contributions", "donor_retention", "cost_per_dollar",
        "fundraising_plan", "board_size", "board_giving_pct", "ed_evaluated", "ed_seat_count",
        "filings_current", "audit_or_review_done", "employee_handbook", "indirect_rate_set",
        "cost_allocation", "filled_seats", "policies",
    }

    def _set_growth(self, org_id):
        """Save Growth Pathway inputs (all optional; a key sent as null is
        cleared, a key left out keeps its saved value) and record the
        resulting stage and score in the history. Body: {"inputs": {...}}."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        new = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}
        unknown = sorted(k for k in new if k not in self.GROWTH_KEYS)
        if unknown:
            return json_response(self, 400, {"error": "unknown inputs: " + ", ".join(unknown)})
        for k in ("filled_seats", "policies"):
            if k in new and new[k] is not None:
                if not isinstance(new[k], list):
                    return json_response(self, 400, {"error": k + " must be a list"})
                valid = growth.SEAT_NAMES if k == "filled_seats" else growth.POLICY_NAMES
                new[k] = [x for x in new[k] if x in valid]
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        row = conn.execute("SELECT inputs_json FROM growth_profiles WHERE org_id=?", (org_id,)).fetchone()
        inputs = _json(row["inputs_json"], {}) if row else {}
        for k, v in new.items():
            if v is None:
                inputs.pop(k, None)
            else:
                inputs[k] = v
        conn.execute(
            "INSERT INTO growth_profiles (org_id, inputs_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(org_id) DO UPDATE SET inputs_json=excluded.inputs_json, updated_at=excluded.updated_at",
            (org_id, json.dumps(inputs), db.now()),
        )
        result = growth_for(conn, org_id) or {}
        if result.get("stage"):
            conn.execute(
                "INSERT INTO growth_history (org_id, stage, score, pillars_json, computed_at) VALUES (?,?,?,?,?)",
                (org_id, result["stage"], result["score"],
                 json.dumps({p["key"]: p["score"] for p in result["pillars"]}), db.now()),
            )
            result = growth_for(conn, org_id)
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"inputs": inputs, "growth": result})

    def _own_org(self, conn, org_id, user_id):
        return conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()

    def _set_legacy(self, org_id):
        """Save Legacy Readiness markers. Body: {"markers": {key: true|false|null}}."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        new = data.get("markers") if isinstance(data.get("markers"), dict) else {}
        unknown = sorted(k for k in new if k not in legacy.MARKER_KEYS)
        if unknown:
            return json_response(self, 400, {"error": "unknown markers: " + ", ".join(unknown)})
        conn = db.get_conn()
        if not self._own_org(conn, org_id, user_id):
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        row = conn.execute("SELECT inputs_json FROM legacy_profiles WHERE org_id=?", (org_id,)).fetchone()
        inputs = _json(row["inputs_json"], {}) if row else {}
        for k, v in new.items():
            if v is None:
                inputs.pop(k, None)
            else:
                inputs[k] = bool(v)
        conn.execute(
            "INSERT INTO legacy_profiles (org_id, inputs_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(org_id) DO UPDATE SET inputs_json=excluded.inputs_json, updated_at=excluded.updated_at",
            (org_id, json.dumps(inputs), db.now()),
        )
        res = legacy_for(conn, org_id)
        conn.execute("INSERT INTO legacy_history (org_id, met, computed_at) VALUES (?,?,?)", (org_id, res["met"], db.now()))
        res = legacy_for(conn, org_id)
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"legacy": res})

    def _get_legacy(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        if not self._own_org(conn, org_id, user_id):
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        res = legacy_for(conn, org_id)
        conn.close()
        return json_response(self, 200, {"legacy": res, "markers": legacy.MARKERS})

    def _add_milestone(self, org_id):
        """Log what happened: {"kind": one of legacy.OUTCOME_KINDS, "note", "happenedOn"}.
        The client's overall score at the time is stored with it."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        kind = str(data.get("kind") or "")
        if kind not in legacy.OUTCOME_KINDS:
            return json_response(self, 400, {"error": "kind must be one of " + ", ".join(legacy.OUTCOME_KINDS)})
        conn = db.get_conn()
        if not self._own_org(conn, org_id, user_id):
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        r = score_org(conn, org_id) or {}
        conn.execute("INSERT INTO client_milestones (org_id, kind, note, happened_on, overall, created_at) VALUES (?,?,?,?,?,?)",
                     (org_id, kind, str(data.get("note") or "")[:500], str(data.get("happenedOn") or "")[:10], r.get("overall"), db.now()))
        conn.commit()
        rows = [dict(x) for x in conn.execute("SELECT id, kind, note, happened_on, overall, created_at FROM client_milestones WHERE org_id=? ORDER BY id", (org_id,)).fetchall()]
        conn.close()
        sync_to_fios(org_id)  # a one-year check-in clears the follow-up in the morning brief
        return json_response(self, 200, {"milestones": rows})

    STORY_CHOICES = ("yes", "no", "later")

    def _close_engagement(self, org_id, save):
        """The last assessment. GET previews the closing summary; POST
        {storyPermission: yes|no|later, note} closes the engagement: it stores
        the summary (overall score and Legacy Readiness at the start and now,
        the gap at the Diagnostic and today), marks the plan closed, logs an
        "Engagement closed" milestone, and sets a check-in one year out that
        shows up in the operations app's morning brief."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json() if save else {}
        story = str(data.get("storyPermission") or "")
        if save and story not in self.STORY_CHOICES:
            return json_response(self, 400, {"error": "storyPermission must be yes, no or later"})
        conn = db.get_conn()
        org = conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        record = _json(org["diagnostic_record"], {}) or {}
        plan = _json(org["improvement_plan"], {}) or {}
        co = record.get("closeout") or {}
        r = score_org(conn, org_id) or {}
        cmp = score_comparison(conn, org_id, r, plan.get("startDate") or "")
        lg = legacy_for(conn, org_id) or {}
        hist = lg.get("history") or []
        g = gap_first(r)
        summary = {
            "overallBefore": cmp["overallBefore"] if cmp else None,
            "overallAfter": round(float(r.get("overall") or 0), 1) if r else None,
            "overallChange": cmp["overallChange"] if cmp else None,
            "baselineDate": cmp["baselineDate"] if cmp else "",
            "legacyBefore": hist[0]["met"] if hist else None,
            "legacyAfter": lg.get("met"),
            "legacyTotal": lg.get("total", 6),
            "gapAtStart": record.get("verifiedConstraint") or "",
            "gapNow": g["name"] if g else "",
            "decision": record.get("decisionAtStake") or "",
        }
        if not save:
            conn.close()
            return json_response(self, 200, {"summary": summary, "closedOn": co.get("closedOn") or "",
                                             "yearCheckinOn": co.get("yearCheckinOn") or "", "storyPermission": co.get("storyPermission") or ""})
        today = _today()
        co.update({"closedOn": today, "yearCheckinOn": _add_days(today, 365), "storyPermission": story,
                   "closingNote": str(data.get("note") or "")[:1000], "closingSummary": summary})
        record["closeout"] = co
        plan["status"] = "closed"
        conn.execute("UPDATE organizations SET diagnostic_record=?, improvement_plan=? WHERE id=?",
                     (json.dumps(record), json.dumps(plan), org_id))
        conn.execute("INSERT INTO client_milestones (org_id, kind, note, happened_on, overall, created_at) VALUES (?,?,?,?,?,?)",
                     (org_id, "engagement_closed", ("Story: " + story + ". " + str(data.get("note") or ""))[:500], today, r.get("overall"), db.now()))
        conn.commit()
        conn.close()
        sync_to_fios(org_id)
        return json_response(self, 200, {"summary": summary, "closedOn": today, "yearCheckinOn": co["yearCheckinOn"], "storyPermission": story})

    def _get_milestones(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        if not self._own_org(conn, org_id, user_id):
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        rows = [dict(x) for x in conn.execute("SELECT id, kind, note, happened_on, overall, created_at FROM client_milestones WHERE org_id=? ORDER BY id", (org_id,)).fetchall()]
        conn.close()
        return json_response(self, 200, {"milestones": rows, "kinds": legacy.OUTCOME_KINDS})

    def _get_validation(self):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        out = validation_record(conn, user_id)
        conn.close()
        return json_response(self, 200, out)

    def _get_case_study(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        out = case_study(conn, org)
        conn.close()
        return json_response(self, 200, out)

    def _get_growth(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        row = conn.execute("SELECT inputs_json FROM growth_profiles WHERE org_id=?", (org_id,)).fetchone()
        result = growth_for(conn, org_id)
        conn.close()
        return json_response(self, 200, {"inputs": _json(row["inputs_json"], {}) if row else {}, "growth": result})

    def _get_score(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        result = score_org(conn, org_id)
        conn.execute(
            "INSERT INTO readiness_scores (org_id, overall, status, dimensions_json, stage, computed_at) VALUES (?,?,?,?,?,?)",
            (org_id, result["overall"], result["status"], json.dumps({"dimensions": result["dimensions"]}), result["stage"], db.now()),
        )
        conn.commit()
        conn.close()
        return json_response(self, 200, result)

    def _get_score_history(self, org_id):
        """Read-side counterpart to GET /score: every past computed score for
        this org, oldest first, so the Console can show a trend instead of
        only ever the latest snapshot. readiness_scores has been an
        append-only log all along (see db.py) - this just surfaces it."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        rows = conn.execute(
            "SELECT overall, status, stage, computed_at FROM readiness_scores WHERE org_id=? ORDER BY computed_at ASC",
            (org_id,),
        ).fetchall()
        conn.close()
        return json_response(self, 200, {"history": [dict(r) for r in rows]})

    # Human-readable labels for the 8 donor-sustainability dimensions, in the
    # same order they appear on the Google Form (sections 2-9). Kept here
    # rather than in db.py since it's presentation-only, not schema.
    DONOR_DIMENSION_LABELS = [
        ("grassroots_cultivation", "Grassroots Cultivation Culture"),
        ("stewardship_infrastructure", "Stewardship Infrastructure"),
        ("engagement_cadence", "Non-Transactional Engagement Cadence"),
        ("first_gift_follow_through", "First-Gift Follow-Through"),
        ("ownership_clarity", "Relationship Ownership Clarity"),
        ("board_readiness", "Board Fundraising Readiness"),
        ("donor_data_maturity", "Donor Data Maturity"),
        ("early_warning_capacity", "Early-Warning Capacity"),
    ]

    # DB column (snake_case) -> the camelCase key the Google Form's evidence_json
    # blob uses for that same dimension (see _ingest_donor_sustainability).
    # Lets the vault view show the freeform evidence text next to each rating
    # instead of just the 1-5 number, without changing the ingest contract.
    DONOR_EVIDENCE_KEYS = {
        "grassroots_cultivation": "grassrootsCultivation",
        "stewardship_infrastructure": "stewardshipInfrastructure",
        "engagement_cadence": "engagementCadence",
        "first_gift_follow_through": "firstGiftFollowThrough",
        "ownership_clarity": "ownershipClarity",
        "board_readiness": "boardReadiness",
        "donor_data_maturity": "donorDataMaturity",
        "early_warning_capacity": "earlyWarningCapacity",
    }

    def _get_full_report(self, org_id):
        """Combined view for the dashboard: this org's GrantPass readiness
        score (financial + manual dimensions) alongside its most recent
        Donor Sustainability & Stewardship Assessment submission, if any.
        These are two separate rubrics fed by two separate intake paths
        (dashboard forms vs. the standalone Google Form), so this endpoint
        is purely a read-side join for display - it writes nothing and
        doesn't touch readiness_scores history the way GET /score does.

        Donor-sustainability responses are matched to this org by stored
        org_id when the ingest-time name match succeeded, OR by a live
        case-insensitive name match as a fallback for responses submitted
        before this org existed in GrantPass (or where the name didn't
        match exactly at ingest time)."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})

        readiness = score_org(conn, org_id)

        rows = conn.execute(
            """SELECT * FROM donor_sustainability_responses
            WHERE org_id=? OR (org_id IS NULL AND lower(org_name)=lower(?))
            ORDER BY submitted_at DESC""",
            (org_id, org["name"]),
        ).fetchall()
        conn.close()

        donor = {"hasData": False, "responseCount": 0, "latest": None, "averageScore": None,
                  "dimensions": [], "history": []}
        if rows:
            latest = dict(rows[0])
            scores_present = [r["average_score"] for r in rows if r["average_score"] is not None]
            donor["hasData"] = True
            donor["responseCount"] = len(rows)
            donor["averageScore"] = round(sum(scores_present) / len(scores_present), 1) if scores_present else None
            donor["latest"] = {
                "submittedAt": latest["submitted_at"],
                "respondentRole": latest["respondent_role"],
                "averageScore": latest["average_score"],
                "finalNotes": latest["final_notes"],
                "evidence": json.loads(latest["evidence_json"] or "{}"),
            }
            donor["dimensions"] = [
                {
                    "key": col, "name": label,
                    "rating": latest[col],
                    "score": round((latest[col] - 1) / 4 * 100, 1) if latest[col] is not None else None,
                    "evidence": donor["latest"]["evidence"].get(self.DONOR_EVIDENCE_KEYS.get(col, ""), ""),
                }
                for col, label in self.DONOR_DIMENSION_LABELS
            ]
            donor["history"] = [
                {"submittedAt": r["submitted_at"], "averageScore": r["average_score"], "respondentRole": r["respondent_role"]}
                for r in rows
            ]

        conn_g = db.get_conn()
        growth_result = growth_for(conn_g, org_id)
        legacy_result = legacy_for(conn_g, org_id)
        gap_result = gap_first(score_org(conn_g, org_id))
        conn_g.close()
        return json_response(self, 200, {
            "org": {"id": org["id"], "name": org["name"]},
            "readiness": readiness,
            "donorSustainability": donor,
            "growth": growth_result,
            "legacy": legacy_result,
            "gapFirst": gap_result,
        })

    def _add_report(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        conn.execute(
            "INSERT INTO report_entries (org_id, update_text, overall_before, overall_after, dimensions_json, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                org_id, data.get("updateText", ""), data.get("overallBefore"), data.get("overallAfter"),
                json.dumps(data.get("dimensions", {})), db.now(),
            ),
        )
        conn.commit()
        conn.close()
        return json_response(self, 201, {"saved": True})

    def _list_reports(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        rows = conn.execute(
            "SELECT * FROM report_entries WHERE org_id=? ORDER BY created_at DESC", (org_id,)
        ).fetchall()
        conn.close()
        return json_response(self, 200, {"reports": [dict(r) for r in rows]})

    # ---------- outcomes (ground truth for the rubric) ----------
    def _add_outcome(self, org_id):
        """Body: {"funderName": str, "result": "funded"|"declined"|"pending",
        "amount": number?, "scoreAtTime": number?, "notes": str?}
        This is the data that eventually lets you check whether the rubric's
        scores actually predict who gets funded - log it every time you learn
        a real outcome, even manually, even for orgs you're advising outside
        this tool."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        if not data.get("funderName") or not data.get("result"):
            return json_response(self, 400, {"error": "funderName and result required"})
        if data["result"] not in ("funded", "declined", "pending"):
            return json_response(self, 400, {"error": "result must be funded, declined, or pending"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        score_at_time = data.get("scoreAtTime")
        if score_at_time is None:
            latest = conn.execute(
                "SELECT overall FROM readiness_scores WHERE org_id=? ORDER BY computed_at DESC LIMIT 1", (org_id,)
            ).fetchone()
            score_at_time = latest["overall"] if latest else None
        conn.execute(
            "INSERT INTO outcomes (org_id, funder_name, result, amount, score_at_time, notes, logged_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (org_id, data["funderName"], data["result"], data.get("amount"), score_at_time, data.get("notes"), db.now()),
        )
        conn.commit()
        conn.close()
        return json_response(self, 201, {"saved": True})

    def _list_outcomes(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        rows = conn.execute(
            "SELECT * FROM outcomes WHERE org_id=? ORDER BY logged_at DESC", (org_id,)
        ).fetchall()
        conn.close()
        return json_response(self, 200, {"outcomes": [dict(r) for r in rows]})

    # ---------- full-account export (backup, given the free-tier disk isn't persistent) ----------
    def _export_account(self):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        orgs = conn.execute("SELECT * FROM organizations WHERE user_id=?", (user_id,)).fetchall()
        export = {"exportedAt": db.now(), "organizations": []}
        for org in orgs:
            org_id = org["id"]
            snapshots = conn.execute(
                "SELECT * FROM financial_snapshots WHERE org_id=? ORDER BY ingested_at", (org_id,)
            ).fetchall()
            manual = conn.execute(
                "SELECT * FROM manual_dimensions WHERE org_id=?", (org_id,)
            ).fetchone()
            scores = conn.execute(
                "SELECT * FROM readiness_scores WHERE org_id=? ORDER BY computed_at", (org_id,)
            ).fetchall()
            reports = conn.execute(
                "SELECT * FROM report_entries WHERE org_id=? ORDER BY created_at", (org_id,)
            ).fetchall()
            outcomes = conn.execute(
                "SELECT * FROM outcomes WHERE org_id=? ORDER BY logged_at", (org_id,)
            ).fetchall()
            export["organizations"].append({
                "org": dict(org),
                "financialSnapshots": [dict(r) for r in snapshots],
                "manualDimensions": dict(manual) if manual else None,
                "scoreHistory": [dict(r) for r in scores],
                "reports": [dict(r) for r in reports],
                "outcomes": [dict(r) for r in outcomes],
                "planActions": [dict(r) for r in conn.execute("SELECT * FROM plan_actions WHERE org_id=? ORDER BY id", (org_id,)).fetchall()],
                "planReviews": [dict(r) for r in conn.execute("SELECT * FROM plan_reviews WHERE org_id=? ORDER BY id", (org_id,)).fetchall()],
            })
        funders = conn.execute("SELECT * FROM funders WHERE user_id=?", (user_id,)).fetchall()
        export["funders"] = [dict(r) for r in funders]
        conn.close()
        return json_response(self, 200, export)

    # ---------- funders ----------
    def _create_funder(self):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        if not data.get("name") or not data.get("weights"):
            return json_response(self, 400, {"error": "name and weights required"})
        conn = db.get_conn()
        cur = conn.execute(
            "INSERT INTO funders (user_id, name, focus, grant_range, approach, weights_json, created_at) "
            "VALUES (?,?,?,?,?,?,?) RETURNING id",
            (
                user_id, data["name"], data.get("focus"), data.get("grantRange"), data.get("approach"),
                json.dumps(data["weights"]), db.now(),
            ),
        )
        funder_id = cur.fetchone()["id"]
        conn.commit()
        conn.close()
        return json_response(self, 201, {"id": funder_id})

    def _list_funders(self):
        conn = db.get_conn()
        rows = conn.execute("SELECT * FROM funders").fetchall()
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            d["weights"] = json.loads(d.pop("weights_json") or "{}")
            out.append(d)
        return json_response(self, 200, {"funders": out})

    def _rank_for_funder(self, funder_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        funder = conn.execute("SELECT * FROM funders WHERE id=?", (funder_id,)).fetchone()
        if not funder:
            conn.close()
            return json_response(self, 404, {"error": "funder not found"})
        weights = json.loads(funder["weights_json"] or "{}")
        orgs = conn.execute("SELECT id, name FROM organizations WHERE user_id=?", (user_id,)).fetchall()

        results = []
        for org in orgs:
            scored = score_org(conn, org["id"])
            total_w = sum(weights.values()) or 1
            weighted = 0.0
            for dim_name, w in weights.items():
                key = scoring.NAME_TO_KEY.get(dim_name)
                if key:
                    weighted += scored["dimensionScores"].get(key, 50) * w
            results.append({
                "orgId": org["id"],
                "orgName": org["name"],
                "readinessScore": scored["overall"],
                "weightedScore": round(weighted / total_w, 1),
            })
        conn.close()
        results.sort(key=lambda r: r["weightedScore"], reverse=True)
        return json_response(self, 200, {"funder": funder["name"], "ranking": results})

    # ---------- donor sustainability (fed by the standalone Google Form) ----------
    def _ingest_donor_sustainability(self):
        """Webhook target for the Apps Script onFormSubmit trigger on the
        'Donor Sustainability & Stewardship Assessment' form. Protected by a
        shared secret (X-Ingest-Secret header), not user Bearer auth, since
        there's no logged-in GrantPass session behind a form submission.

        Body:
        {
          "orgName": str, "respondentRole": str?,
          "ratings": {"grassrootsCultivation": 1-5, "stewardshipInfrastructure": 1-5,
                       "engagementCadence": 1-5, "firstGiftFollowThrough": 1-5,
                       "ownershipClarity": 1-5, "boardReadiness": 1-5,
                       "donorDataMaturity": 1-5, "earlyWarningCapacity": 1-5},
          "evidence": {<same 8 keys>: str}, "finalNotes": str?,
          "formResponseId": str?, "submittedAt": str? (ISO)
        }"""
        if not check_ingest_secret(self):
            return json_response(self, 401, {"error": "invalid or missing ingest secret"})
        data = self._read_json()
        ratings = data.get("ratings") or {}
        keys = [
            "grassrootsCultivation", "stewardshipInfrastructure", "engagementCadence",
            "firstGiftFollowThrough", "ownershipClarity", "boardReadiness",
            "donorDataMaturity", "earlyWarningCapacity",
        ]
        col_for_key = {
            "grassrootsCultivation": "grassroots_cultivation",
            "stewardshipInfrastructure": "stewardship_infrastructure",
            "engagementCadence": "engagement_cadence",
            "firstGiftFollowThrough": "first_gift_follow_through",
            "ownershipClarity": "ownership_clarity",
            "boardReadiness": "board_readiness",
            "donorDataMaturity": "donor_data_maturity",
            "earlyWarningCapacity": "early_warning_capacity",
        }
        present = [ratings[k] for k in keys if isinstance(ratings.get(k), (int, float))]
        avg_score = round(((sum(present) / len(present)) - 1) / 4 * 100, 1) if present else None

        conn = db.get_conn()
        org_id = None
        org_name = (data.get("orgName") or "").strip()
        if org_name:
            match = conn.execute(
                "SELECT id FROM organizations WHERE lower(name)=lower(?) LIMIT 1", (org_name,)
            ).fetchone()
            if match:
                org_id = match["id"]
        cur = conn.execute(
            """INSERT INTO donor_sustainability_responses
            (org_id, org_name, respondent_role, grassroots_cultivation, stewardship_infrastructure,
             engagement_cadence, first_gift_follow_through, ownership_clarity, board_readiness,
             donor_data_maturity, early_warning_capacity, average_score, evidence_json, final_notes,
             form_response_id, submitted_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
            (
                org_id, org_name or None, data.get("respondentRole"),
                ratings.get("grassrootsCultivation"), ratings.get("stewardshipInfrastructure"),
                ratings.get("engagementCadence"), ratings.get("firstGiftFollowThrough"),
                ratings.get("ownershipClarity"), ratings.get("boardReadiness"),
                ratings.get("donorDataMaturity"), ratings.get("earlyWarningCapacity"),
                avg_score, json.dumps(data.get("evidence") or {}), data.get("finalNotes"),
                data.get("formResponseId"), data.get("submittedAt") or db.now(),
            ),
        )
        response_id = cur.fetchone()["id"]
        conn.commit()
        conn.close()
        return json_response(self, 201, {"saved": True, "id": response_id, "orgId": org_id, "averageScore": avg_score})

    def _list_donor_sustainability(self):
        """Requires normal user Bearer auth (this is personal data once
        read back), unlike the ingest endpoint. Optional ?org=<substring>
        filter on org_name for convenience."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        query = urlparse(self.path).query
        org_filter = None
        for part in query.split("&"):
            if part.startswith("org="):
                from urllib.parse import unquote_plus
                org_filter = unquote_plus(part[4:])
        conn = db.get_conn()
        if org_filter:
            rows = conn.execute(
                "SELECT * FROM donor_sustainability_responses WHERE org_name LIKE ? ORDER BY submitted_at DESC",
                (f"%{org_filter}%",),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM donor_sustainability_responses ORDER BY submitted_at DESC"
            ).fetchall()
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["evidence"] = json.loads(d.pop("evidence_json") or "{}")
            except Exception:
                d["evidence"] = {}
            out.append(d)
        return json_response(self, 200, {"responses": out})

    # ---------- public demo (no auth, no account required) ----------
    def _demo_score(self):
        """Powers the marketing site's "paste your org, get scored" live
        demo. Deliberately outside auth/org creation - a visitor gets a
        real scorecard with zero setup, same 7-dimension FUND rubric used
        everywhere else in the system (see demo_scoring.py for how a
        paragraph becomes dimension scores)."""
        data = self._read_json()
        description = (data.get("description") or "").strip()
        org_name = (data.get("orgName") or "").strip()[:200]
        stage = (data.get("stage") or scoring.DEFAULT_STAGE).strip().upper()
        if stage not in scoring.STAGE_WEIGHTS:
            stage = scoring.DEFAULT_STAGE
        if len(description) < demo_scoring.MIN_CHARS:
            return json_response(
                self, 400,
                {"error": f"description must be at least {demo_scoring.MIN_CHARS} characters"},
            )
        description = description[: demo_scoring.MAX_CHARS]
        result = demo_scoring.score_description(description, stage)
        band_label = (result.get("decisionBand") or {}).get("interpretation") or result.get("status")
        result["score_ref"] = auth.make_score_ref(stage=stage, score=result["overall"], band=band_label, source="demo")
        conn = db.get_conn()
        cur = conn.execute(
            "INSERT INTO demo_score_log (overall, dimensions_json, method, stage, org_name, created_at) VALUES (?,?,?,?,?,?) RETURNING id",
            (result["overall"], json.dumps(result["dimensions"]), result["method"], stage, org_name or None, db.now()),
        )
        log_row = cur.fetchone()
        result["demoScoreLogId"] = log_row["id"] if log_row else None
        conn.commit()
        conn.close()
        return json_response(self, 200, result)

    def _demo_benchmarks(self):
        """Aggregate-only readout of every /demo/score call so far - no
        text, no per-visitor data, just counts and averages. Optional
        ?stage=BUILD|FUND|SUSTAIN filters to one lifecycle stage; omitted
        or unrecognized falls back to all stages combined."""
        query = urlparse(self.path).query
        stage_filter = None
        for part in query.split("&"):
            if part.startswith("stage="):
                from urllib.parse import unquote_plus
                candidate = unquote_plus(part[6:]).strip().upper()
                if candidate in scoring.STAGE_WEIGHTS:
                    stage_filter = candidate
        conn = db.get_conn()
        if stage_filter:
            rows = conn.execute(
                "SELECT overall, dimensions_json FROM demo_score_log WHERE stage=?", (stage_filter,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT overall, dimensions_json FROM demo_score_log").fetchall()
        conn.close()
        if not rows:
            return json_response(self, 200, {"count": 0, "averageOverall": None, "dimensionAverages": {}})
        count = len(rows)
        overalls = [r["overall"] for r in rows if r["overall"] is not None]
        avg_overall = round(sum(overalls) / len(overalls), 1) if overalls else None
        sums, counts = {}, {}
        for r in rows:
            try:
                dims = json.loads(r["dimensions_json"])
            except Exception:
                continue
            for d in dims:
                sums[d["key"]] = sums.get(d["key"], 0) + d["score"]
                counts[d["key"]] = counts.get(d["key"], 0) + 1
        dim_avgs = {k: round(sums[k] / counts[k], 1) for k in sums}
        return json_response(self, 200, {"count": count, "averageOverall": avg_overall, "dimensionAverages": dim_avgs})

    def _demo_lead(self):
        """Optional, non-blocking email capture shown after a free
        scorecard result renders: 'want this emailed to you, or a link to
        come back to it later'. Attaches an email address to an
        already-logged demo_score_log row by id. Never required, never
        gates the score itself - a visitor who skips this still has their
        full result on screen."""
        data = self._read_json()
        log_id = data.get("demoScoreLogId")
        email = (data.get("email") or "").strip().lower()
        if not isinstance(log_id, int) or "@" not in email or len(email) > 254:
            return json_response(self, 400, {"error": "a valid demoScoreLogId and email are required"})
        conn = db.get_conn()
        conn.execute("UPDATE demo_score_log SET email=? WHERE id=?", (email, log_id))
        conn.commit()
        row = conn.execute(
            "SELECT id, overall, dimensions_json, stage, org_name FROM demo_score_log WHERE id=?", (log_id,)
        ).fetchone()
        conn.close()
        # Straight into the operations app's Prospecting view (best effort;
        # sourceRef "scorecard-<id>" keeps repeats from duplicating).
        emailed = False
        if row:
            row = dict(row)
            os_added = os_sync.push_prospect(row, email)
            overall = row.get("overall") or 0
            band_info = scoring.decision_band_for(overall) or {}
            band = band_info.get("interpretation") or ""
            stage = row.get("stage") or scoring.DEFAULT_STAGE
            ref = auth.make_score_ref(stage=stage, score=overall, band=band, source="demo")
            continue_url = (
                "https://franklyinspired.associates/?score_ref=" + urllib.parse.quote(ref)
                + "&stage=" + urllib.parse.quote(stage) + "#contact"
            ) if ref else ""
            emailed = os_sync.send_results_email(
                row, email, os_added, band=band, decision=band_info.get("decision") or "", continue_url=continue_url
            )
        return json_response(self, 200, {"ok": True, "emailed": emailed})

    DEMO_EVENT_TYPES = {"page_view", "stage_selected", "cta_pricing", "cta_schedule"}

    def _demo_event(self):
        """Lightweight funnel-instrumentation beacon from the public
        marketing page: page loads, which lifecycle stage a visitor picks,
        and clicks on the two bottom-of-page CTAs (See Pricing / Schedule a
        Conversation). No free text, no PII - just enough to answer which
        stage actually gets picked and how far people get, the real
        product-market-fit signal the page had no way to produce before."""
        data = self._read_json()
        event = (data.get("event") or "").strip()
        if event not in self.DEMO_EVENT_TYPES:
            return json_response(self, 400, {"error": "unrecognized event"})
        stage = (data.get("stage") or "").strip().upper()
        if stage not in scoring.STAGE_WEIGHTS:
            stage = None
        log_id = data.get("demoScoreLogId")
        log_id = log_id if isinstance(log_id, int) else None
        conn = db.get_conn()
        conn.execute(
            "INSERT INTO funnel_events (event, stage, demo_score_log_id, created_at) VALUES (?,?,?,?)",
            (event, stage, log_id, db.now()),
        )
        conn.commit()
        conn.close()
        return json_response(self, 200, {"ok": True})

    def _demo_funnel_summary(self):
        """Practice-internal read: how the free scorecard funnel is
        actually performing, by lifecycle stage - page views, stage picks,
        completed scores, emails captured, and clicks on each bottom CTA.
        Protected by a shared secret (X-Admin-Secret), not user Bearer
        auth, since this reports on the practice's own marketing funnel,
        not any one registered user's account."""
        if not check_admin_secret(self):
            return json_response(self, 401, {"error": "missing or invalid X-Admin-Secret"})
        conn = db.get_conn()
        event_rows = conn.execute(
            "SELECT event, stage, COUNT(*) as n FROM funnel_events GROUP BY event, stage"
        ).fetchall()
        score_rows = conn.execute(
            "SELECT stage, COUNT(*) as n, COUNT(email) as with_email FROM demo_score_log GROUP BY stage"
        ).fetchall()
        conn.close()

        summary = {}

        def bucket(stage_key):
            key = stage_key or "UNKNOWN"
            return summary.setdefault(key, {
                "pageViews": 0, "stageSelected": 0, "scoresCompleted": 0,
                "emailsCaptured": 0, "ctaPricingClicks": 0, "ctaScheduleClicks": 0,
            })

        for r in event_rows:
            b = bucket(r["stage"])
            if r["event"] == "page_view":
                b["pageViews"] += r["n"]
            elif r["event"] == "stage_selected":
                b["stageSelected"] += r["n"]
            elif r["event"] == "cta_pricing":
                b["ctaPricingClicks"] += r["n"]
            elif r["event"] == "cta_schedule":
                b["ctaScheduleClicks"] += r["n"]
        for r in score_rows:
            b = bucket(r["stage"])
            b["scoresCompleted"] += r["n"]
            b["emailsCaptured"] += r["with_email"]
        return json_response(self, 200, {"byStage": summary})

    # ---------- compliance calendar ----------
    def _list_compliance(self, org_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        rows = conn.execute(
            "SELECT * FROM compliance_items WHERE org_id=? ORDER BY (due_date IS NULL), due_date ASC", (org_id,)
        ).fetchall()
        conn.close()
        return json_response(self, 200, {"items": [dict(r) for r in rows]})

    def _create_compliance(self, org_id):
        """Body: {"title": str, "category": str?, "dueDate": "YYYY-MM-DD"?,
        "recurrence": str?, "notes": str?}"""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        if not data.get("title"):
            return json_response(self, 400, {"error": "title required"})
        conn = db.get_conn()
        org = conn.execute("SELECT id FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        cur = conn.execute(
            "INSERT INTO compliance_items (org_id, title, category, due_date, status, recurrence, notes, created_at) "
            "VALUES (?,?,?,?,?,?,?,?) RETURNING id",
            (org_id, data["title"], data.get("category"), data.get("dueDate"), "open",
             data.get("recurrence"), data.get("notes"), db.now()),
        )
        item_id = cur.fetchone()["id"]
        conn.commit()
        conn.close()
        return json_response(self, 201, {"id": item_id})

    def _update_compliance(self, item_id):
        """Body: any subset of {"title","category","dueDate","status","recurrence","notes"}.
        Ownership is checked via a join on organizations.user_id since
        compliance_items don't carry user_id directly."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        data = self._read_json()
        conn = db.get_conn()
        row = conn.execute(
            "SELECT ci.* FROM compliance_items ci JOIN organizations o ON o.id=ci.org_id "
            "WHERE ci.id=? AND o.user_id=?", (item_id, user_id)
        ).fetchone()
        if not row:
            conn.close()
            return json_response(self, 404, {"error": "not found"})
        f = dict(row)
        for key, col in (("title", "title"), ("category", "category"), ("dueDate", "due_date"),
                          ("recurrence", "recurrence"), ("notes", "notes")):
            if key in data:
                f[col] = data[key]
        completed_at = f.get("completed_at")
        if "status" in data:
            f["status"] = data["status"]
            completed_at = db.now() if data["status"] == "done" else None
        conn.execute(
            "UPDATE compliance_items SET title=?, category=?, due_date=?, status=?, recurrence=?, notes=?, completed_at=? WHERE id=?",
            (f["title"], f["category"], f["due_date"], f["status"], f["recurrence"], f["notes"], completed_at, item_id),
        )
        conn.commit()
        conn.close()
        return json_response(self, 200, {"saved": True})

    def _delete_compliance(self, item_id):
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        row = conn.execute(
            "SELECT ci.id FROM compliance_items ci JOIN organizations o ON o.id=ci.org_id "
            "WHERE ci.id=? AND o.user_id=?", (item_id, user_id)
        ).fetchone()
        if not row:
            conn.close()
            return json_response(self, 404, {"error": "not found"})
        conn.execute("DELETE FROM compliance_items WHERE id=?", (item_id,))
        conn.commit()
        conn.close()
        return json_response(self, 200, {"deleted": True})

    # ---------- funder-ready report sharing ----------
    def _create_share_link(self, org_id):
        """Generates (or returns the existing) public share token for this
        org, so a nonprofit can hand a link straight to a funder without
        giving them a GrantPass login."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        token = org["share_token"] if "share_token" in org.keys() else None
        if not token:
            token = secrets.token_urlsafe(16)
            conn.execute("UPDATE organizations SET share_token=? WHERE id=?", (token, org_id))
            conn.commit()
        conn.close()
        return json_response(self, 200, {"shareToken": token})

    def _create_client_link(self, org_id):
        """The client's own portal link (report.html?client=...). Unlike the
        funder link it also shows outcomes, progress updates, the next
        session, and the documents folder."""
        user_id = get_auth_user(self)
        if not user_id:
            return json_response(self, 401, {"error": "auth required"})
        conn = db.get_conn()
        org = conn.execute("SELECT * FROM organizations WHERE id=? AND user_id=?", (org_id, user_id)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "org not found"})
        token = org["client_token"] if "client_token" in org.keys() else None
        if not token:
            token = secrets.token_urlsafe(18)
            conn.execute("UPDATE organizations SET client_token=? WHERE id=?", (token, org_id))
            conn.commit()
        conn.close()
        return json_response(self, 200, {"clientToken": token})

    def _get_public_report(self, token, client=False):
        """Unauthenticated, read-only counterpart to /orgs/{id}/full-report,
        looked up by share token instead of Bearer auth + ownership. This is
        the link a nonprofit hands to a funder - deliberately a smaller
        payload than the logged-in full report (no internal notes)."""
        conn = db.get_conn()
        column = "client_token" if client else "share_token"
        org = conn.execute(f"SELECT * FROM organizations WHERE {column}=?", (token,)).fetchone()
        if not org:
            conn.close()
            return json_response(self, 404, {"error": "not found"})
        org_id = org["id"]
        readiness = score_org(conn, org_id)
        rows = conn.execute(
            "SELECT * FROM donor_sustainability_responses WHERE org_id=? OR (org_id IS NULL AND lower(org_name)=lower(?)) "
            "ORDER BY submitted_at DESC",
            (org_id, org["name"]),
        ).fetchall()
        compliance_rows = conn.execute(
            "SELECT title, category, due_date, status FROM compliance_items WHERE org_id=? "
            "ORDER BY (due_date IS NULL), due_date ASC", (org_id,)
        ).fetchall()
        # Overall score over time, so the client page can show progress
        # between diagnostics (one point per day, latest score that day).
        history_rows = conn.execute(
            "SELECT overall, computed_at FROM readiness_scores WHERE org_id=? ORDER BY computed_at ASC", (org_id,)
        ).fetchall()
        conn.close()
        by_day = {}
        for r in history_rows:
            day = str(r["computed_at"])[:10]
            if day and r["overall"] is not None:
                by_day[day] = round(float(r["overall"]), 1)
        history = [{"date": d, "overall": v} for d, v in sorted(by_day.items())][-24:]
        updates, outcomes, portal, evidence = [], [], None, None
        if client:
            conn2 = db.get_conn()
            updates = conn2.execute(
                "SELECT update_text, overall_before, overall_after, created_at FROM report_entries WHERE org_id=? "
                "ORDER BY created_at DESC LIMIT 20", (org_id,)
            ).fetchall()
            outcomes = conn2.execute(
                "SELECT funder_name, result, amount, logged_at FROM outcomes WHERE org_id=? ORDER BY logged_at DESC LIMIT 20",
                (org_id,),
            ).fetchall()
            # Evidence on file: what backs each scored dimension, plus a
            # dated log of evidence added through check-ins and finished
            # plan actions. Client-only: a funder share link doesn't get it.
            ev_row = conn2.execute("SELECT evidence_json, updated_at FROM manual_dimensions WHERE org_id=?", (org_id,)).fetchone()
            try:
                ev_dims = json.loads(ev_row["evidence_json"] or "{}") if ev_row else {}
            except Exception:
                ev_dims = {}
            ev_log = []
            for r in conn2.execute("SELECT review_date, evidence_added FROM plan_reviews WHERE org_id=? AND COALESCE(evidence_added,'')<>'' ORDER BY review_date DESC LIMIT 30", (org_id,)).fetchall():
                ev_log.append({"date": str(r["review_date"])[:10], "text": r["evidence_added"], "from": "Weekly check-in"})
            for r in conn2.execute("SELECT title, done_evidence, completed_at, updated_at FROM plan_actions WHERE org_id=? AND status='done' AND COALESCE(done_evidence,'')<>''", (org_id,)).fetchall():
                ev_log.append({"date": str(r["completed_at"] or r["updated_at"] or "")[:10], "text": r["done_evidence"], "from": "Plan action: " + r["title"]})
            ev_log.sort(key=lambda x: x["date"], reverse=True)
            evidence = {"dimensions": {k: {"note": str((v or {}).get("note") or "")[:600], "source": str((v or {}).get("source") or "")[:500]} for k, v in ev_dims.items() if isinstance(v, dict)},
                        "updatedAt": str(ev_row["updated_at"])[:10] if ev_row else "", "log": ev_log[:40]}
            conn2.close()
            keys = org.keys()
            portal = {
                "nextSessionAt": (org["next_session_at"] if "next_session_at" in keys else "") or "",
                "nextSessionNote": (org["next_session_note"] if "next_session_note" in keys else "") or "",
                "documentsUrl": (org["documents_url"] if "documents_url" in keys else "") or "",
            }
            try:
                portal["record"] = json.loads(org["diagnostic_record"] or "{}") if "diagnostic_record" in keys else {}
            except Exception:
                portal["record"] = {}
            try:
                portal["selfScores"] = json.loads(org["self_scores"] or "{}") if "self_scores" in keys else {}
            except Exception:
                portal["selfScores"] = {}
            conn3 = db.get_conn()
            portal["improvement"] = plan_bundle(conn3, org)
            portal["comparison"] = score_comparison(conn3, org_id, readiness, ((portal["improvement"] or {}).get("plan") or {}).get("startDate") or "")
            pv = perception_summary(conn3, org_id)
            portal["perception"] = {k: pv[k] for k in ("respondents", "byRole", "dimensions")}
            try:
                portal["growth"] = growth_for(conn3, org_id)
            except Exception:  # noqa: BLE001 - the portal must still load
                portal["growth"] = None
            conn3.close()

        donor = {"hasData": False, "responseCount": 0, "averageScore": None}
        if rows:
            scores_present = [r["average_score"] for r in rows if r["average_score"] is not None]
            donor["hasData"] = True
            donor["responseCount"] = len(rows)
            donor["averageScore"] = round(sum(scores_present) / len(scores_present), 1) if scores_present else None

        return json_response(self, 200, {
            "org": {"name": org["name"]},
            "readiness": readiness,
            "donorSustainability": donor,
            "compliance": [dict(r) for r in compliance_rows],
            "history": history,
            **({"updates": [dict(r) for r in updates], "outcomes": [dict(r) for r in outcomes], "portal": portal, "evidence": evidence} if client else {}),
        })

def main():
    port = int(os.environ.get("PORT", 8420))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"GrantPass backend listening on http://0.0.0.0:{port} (db: {db.DB_KIND})")
    server.serve_forever()

if __name__ == "__main__":
    main()
