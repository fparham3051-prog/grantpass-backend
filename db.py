"""
Postgres persistence layer (Neon). Real, hosted, relational - not
localStorage, not local SQLite (Render's free web-service tier has no
persistent disk, so an on-disk SQLite file gets wiped on every deploy and
likely every idle spin-down; Neon's free Postgres tier survives both).

Schema mirrors the data model from the GrantPass spec: Organization,
FinancialSnapshot (from ingested 990 data), ReadinessScore, Funder,
ReportEntry (the continuous-reporting history).

server.py's ~40 query call sites were written against sqlite3's API:
conn.execute(sql, params) returning a cursor you fetchone()/fetchall() on
directly, with dict-like Row access (row["col"], dict(row)). Rather than
rewrite every call site for psycopg2's different API, PGConnection below
presents that same sqlite3-shaped surface backed by psycopg2 - so almost
none of server.py needed to change. The one real behavioral gap is
cursor.lastrowid, which Postgres doesn't have; the handful of INSERT call
sites that used it were updated to add RETURNING id and read
cur.fetchone()["id"] instead - see server.py's _register, _create_org,
_create_compliance, _create_funder, _ingest_donor_sustainability.

Requires DATABASE_URL to be set (a full postgres:// connection string).
"""
import os
import datetime

import psycopg2
import psycopg2.extras

DATABASE_URL = os.environ.get("DATABASE_URL", "")
DB_KIND = "postgres"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS organizations (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    ein TEXT,
    description TEXT,
    share_token TEXT,
    stage TEXT DEFAULT 'FUND',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS financial_snapshots (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    source TEXT NOT NULL,
    fiscal_year TEXT,
    total_revenue REAL,
    total_expenses REAL,
    total_assets REAL,
    net_assets REAL,
    contributions_revenue REAL,
    program_revenue REAL,
    ingested_at TEXT NOT NULL
);

-- Append-only history of computed overall scores (for trend/audit purposes).
CREATE TABLE IF NOT EXISTS readiness_scores (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    overall REAL,
    status TEXT,
    dimensions_json TEXT,
    stage TEXT DEFAULT 'FUND',
    computed_at TEXT NOT NULL
);

-- Current-state manual (or future LLM-sourced) input for the 7 dimensions
-- that aren't derived from ingested financial data. One row per org,
-- upserted - deliberately separate from readiness_scores (history) so a
-- computed-score log entry can never shadow the latest manual input.
CREATE TABLE IF NOT EXISTS manual_dimensions (
    org_id INTEGER PRIMARY KEY REFERENCES organizations(id),
    dimensions_json TEXT NOT NULL,
    evidence_json TEXT DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS funders (
    id SERIAL PRIMARY KEY,
    user_id INTEGER REFERENCES users(id),
    name TEXT NOT NULL,
    focus TEXT,
    grant_range TEXT,
    approach TEXT,
    weights_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_entries (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    update_text TEXT NOT NULL,
    overall_before REAL,
    overall_after REAL,
    dimensions_json TEXT,
    created_at TEXT NOT NULL
);

-- Real-world funding outcomes tied to a specific org and (optionally) the
-- readiness score at the time the outcome is logged. This is the ground-truth
-- capture that lets the rubric eventually be validated or corrected against
-- actual funder decisions, instead of only ever scoring against itself. It's
-- also the first piece of genuinely proprietary data this system produces -
-- nothing here is derivable from public 990 data.
CREATE TABLE IF NOT EXISTS outcomes (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    funder_name TEXT NOT NULL,
    result TEXT NOT NULL,
    amount REAL,
    score_at_time REAL,
    notes TEXT,
    logged_at TEXT NOT NULL
);

-- Raw responses from the standalone "Donor Sustainability & Stewardship
-- Assessment" Google Form, pushed here by an Apps Script onFormSubmit
-- trigger. Deliberately NOT foreign-keyed to organizations(id): the form
-- captures org_name as free text from whoever fills it out, so there's no
-- guaranteed match to an authenticated user's org record at ingest time.
-- This is a second, complementary rubric (donor retention/stewardship) -
-- not a straight substitute for one of the 7 manual_dimensions keys - so it
-- gets its own table rather than being folded into manual_dimensions.
-- org_id stays nullable for a later manual/fuzzy-match linking step.
CREATE TABLE IF NOT EXISTS donor_sustainability_responses (
    id SERIAL PRIMARY KEY,
    org_id INTEGER REFERENCES organizations(id),
    org_name TEXT,
    respondent_role TEXT,
    grassroots_cultivation INTEGER,
    stewardship_infrastructure INTEGER,
    engagement_cadence INTEGER,
    first_gift_follow_through INTEGER,
    ownership_clarity INTEGER,
    board_readiness INTEGER,
    donor_data_maturity INTEGER,
    early_warning_capacity INTEGER,
    average_score REAL,
    evidence_json TEXT,
    final_notes TEXT,
    form_response_id TEXT,
    submitted_at TEXT NOT NULL
);

-- Compliance calendar: filing deadlines, policy review dates, board
-- approval cycles. Its own table (not folded into manual_dimensions)
-- because it's an ongoing operational checklist, not a point-in-time
-- score -- the thing Salesforce/Asana-style stacks don't give nonprofits:
-- one place to see what's due, when.
CREATE TABLE IF NOT EXISTS compliance_items (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    title TEXT NOT NULL,
    category TEXT,
    due_date TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    recurrence TEXT,
    notes TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL
);

-- Log of every public /demo/score call (the marketing site's "paste your
-- org, get scored" live demo) - aggregate-only reads (see
-- server.py:_demo_benchmarks), never exposed per-row. stage is one of
-- BUILD/FUND/SUSTAIN (see scoring.STAGE_WEIGHTS); defaults to FUND for
-- rows logged before the stage argument existed.
CREATE TABLE IF NOT EXISTS demo_score_log (
    id SERIAL PRIMARY KEY,
    overall REAL,
    dimensions_json TEXT,
    method TEXT,
    stage TEXT DEFAULT 'FUND',
    org_name TEXT,
    email TEXT,
    created_at TEXT NOT NULL
);

-- Lightweight funnel instrumentation from the public marketing page: page
-- loads, which lifecycle stage a visitor picks, and clicks on the two
-- bottom-of-page CTAs (See Pricing / Schedule a Conversation). No free
-- text, no PII - just enough to tell which stage actually gets picked and
-- how far people get, which is the real product-market-fit signal the
-- page had no way to produce before. demo_score_log_id optionally links a
-- CTA click back to the specific completed score that led to it.
-- The 90-Day Improvement Plan: the second half of the loop (execute,
-- review, standardize). The plan header (target, baseline, start date,
-- leading signs) lives on organizations.improvement_plan as JSON; the
-- actions and the review log are rows here. Clients can update an action's
-- status and log a weekly check-in from their portal, so updated_by / by_whom
-- record which side wrote it.
CREATE TABLE IF NOT EXISTS plan_actions (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    title TEXT NOT NULL,
    owner TEXT DEFAULT '',
    due_date TEXT DEFAULT '',
    done_evidence TEXT DEFAULT '',
    status TEXT DEFAULT 'not_started',
    note TEXT DEFAULT '',
    position INTEGER DEFAULT 0,
    updated_by TEXT DEFAULT 'consultant',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

-- Weekly check-ins (15 minutes: done, blocked, evidence added, decision
-- needed, next), monthly constraint reviews, and the 90-day review (did the
-- actions happen, are the leading signs moving, does the diagnosis hold,
-- should the plan change). The full evidence-based reassessment is at six
-- months and is a rescoring, not a row here.
CREATE TABLE IF NOT EXISTS plan_reviews (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    kind TEXT NOT NULL DEFAULT 'weekly',
    review_date TEXT NOT NULL,
    completed TEXT DEFAULT '',
    blocked TEXT DEFAULT '',
    evidence_added TEXT DEFAULT '',
    decision_needed TEXT DEFAULT '',
    next_steps TEXT DEFAULT '',
    signs_moving TEXT DEFAULT '',
    diagnosis_holds BOOLEAN,
    plan_change TEXT DEFAULT '',
    by_whom TEXT DEFAULT 'consultant',
    created_at TEXT NOT NULL
);

-- Several perspectives: leaders (ED, board, staff) rate the organization on
-- the same 21 practices as the free self-assessment, through a private
-- survey link. Answers are 1-5 on the evidence rubric; dim_scores is the
-- 0-100 average per dimension key. Shown beside the verified scores.
CREATE TABLE IF NOT EXISTS perception_responses (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    role TEXT DEFAULT '',
    name TEXT DEFAULT '',
    answers TEXT NOT NULL,
    dim_scores TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Growth Pathway inputs (growth.py), one row per org, plus a history of
-- each assessment so stage movement can be shown over time.
CREATE TABLE IF NOT EXISTS growth_profiles (
    org_id INTEGER PRIMARY KEY REFERENCES organizations(id),
    inputs_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS growth_history (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    stage INTEGER,
    score INTEGER,
    pillars_json TEXT DEFAULT '{}',
    computed_at TEXT NOT NULL
);

-- Legacy Readiness markers (legacy.py), one row per org, plus history.
CREATE TABLE IF NOT EXISTS legacy_profiles (
    org_id INTEGER PRIMARY KEY REFERENCES organizations(id),
    inputs_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS legacy_history (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    met INTEGER,
    computed_at TEXT NOT NULL
);

-- Milestones beyond grant results (expansion, leadership transition) logged
-- against a client with its overall score at the time, for the validation
-- record. Grant results live in the outcomes table above.
CREATE TABLE IF NOT EXISTS client_milestones (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    kind TEXT NOT NULL,
    note TEXT DEFAULT '',
    happened_on TEXT DEFAULT '',
    overall REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS funnel_events (
    id SERIAL PRIMARY KEY,
    event TEXT NOT NULL,
    stage TEXT,
    demo_score_log_id INTEGER,
    created_at TEXT NOT NULL
);
"""


def _translate(sql):
    """server.py's call sites are written against sqlite3's '?' placeholder
    style. None of the queries embed a literal '?' character outside of
    placeholders, so a straight replace to psycopg2's '%s' style is safe."""
    return sql.replace("?", "%s")


class _Cursor:
    """Wraps a psycopg2 RealDictCursor so callers can keep doing
    cur.fetchone()/cur.fetchall() and get dict-like rows (row["col"],
    dict(row), "key" in row) exactly like sqlite3.Row gave them."""

    def __init__(self, cur):
        self._cur = cur

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def lastrowid(self):
        # Postgres cursors have no lastrowid - call sites that need the
        # new row's id use "... RETURNING id" in the INSERT and read it
        # via fetchone()["id"] instead. If this raises, a call site was
        # missed during the SQLite -> Postgres migration.
        raise AttributeError(
            "Postgres cursors have no lastrowid - use RETURNING id + fetchone() instead"
        )


class PGConnection:
    """Thin sqlite3.Connection-shaped wrapper around a psycopg2 connection,
    so the query call sites throughout server.py didn't need a rewrite when
    the storage engine moved from SQLite to Postgres."""

    def __init__(self, pg_conn):
        self._conn = pg_conn

    def execute(self, sql, params=()):
        cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(_translate(sql), params)
        return _Cursor(cur)

    def executescript(self, sql):
        cur = self._conn.cursor()
        cur.execute(sql)
        cur.close()

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def get_conn():
    pg_conn = psycopg2.connect(DATABASE_URL)
    return PGConnection(pg_conn)


def init_db():
    conn = get_conn()
    conn.executescript(SCHEMA)
    # Postgres supports ADD COLUMN IF NOT EXISTS natively, so no try/except
    # migration dance is needed here the way SQLite would have required -
    # this is a no-op once the column exists.
    conn.executescript("ALTER TABLE demo_score_log ADD COLUMN IF NOT EXISTS stage TEXT DEFAULT 'FUND';")
    # Optional org name (already collected on the form, previously never
    # sent) and optional email (captured after the result renders, via a
    # soft, dismissible "email me this" prompt - never required, never
    # gates the score itself). Both nullable: the anonymous free scorecard
    # keeps working exactly as before for anyone who skips them.
    conn.executescript("ALTER TABLE demo_score_log ADD COLUMN IF NOT EXISTS org_name TEXT;")
    conn.executescript("ALTER TABLE demo_score_log ADD COLUMN IF NOT EXISTS email TEXT;")
    conn.executescript("ALTER TABLE organizations ADD COLUMN IF NOT EXISTS stage TEXT DEFAULT 'FUND';")
    # Candid Seal of Transparency level the client currently holds
    # (bronze/silver/gold/platinum, '' for none). See candid_seal.py.
    conn.executescript("ALTER TABLE organizations ADD COLUMN IF NOT EXISTS candid_seal TEXT DEFAULT '';")
    # Client portal fields (report.html): the next scheduled session and a
    # link to the client's shared documents folder. Set from the console.
    conn.executescript(
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS next_session_at TEXT DEFAULT '';"
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS next_session_note TEXT DEFAULT '';"
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS documents_url TEXT DEFAULT '';"
        # Separate from share_token (the funder link): the client's own
        # portal link also shows outcomes, updates, and session details.
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS client_token TEXT;"
        # The Diagnostic record (JSON): trigger, presenting problem in the
        # client's words, verified constraint, next in line, whether they
        # differed, and the closeout. Feeds the hidden-problem rate.
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS diagnostic_record TEXT DEFAULT '';"
        # Link to the operations app (FIOS): external_ref is the FIOS
        # pipeline deal id; self_scores is the client's own free-tool or
        # scorecard result by dimension key (JSON), shown beside the
        # verified scores.
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS external_ref TEXT;"
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS self_scores TEXT DEFAULT '';"
        # 90-Day Improvement Plan header (JSON): target, baseline, dimension,
        # startDate, leadingSigns, reviewDay. Actions and reviews are in
        # plan_actions / plan_reviews.
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS improvement_plan TEXT DEFAULT '';"
        # Several perspectives: the private survey link for leaders.
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS survey_token TEXT;"
        # Weekly check-in reminders go to this person.
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS client_contact_name TEXT DEFAULT '';"
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS client_contact_email TEXT DEFAULT '';"
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS reminders_on BOOLEAN DEFAULT TRUE;"
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS last_reminded_at TEXT DEFAULT '';"
        # The six-month review records which standard-practice items held.
        "ALTER TABLE plan_reviews ADD COLUMN IF NOT EXISTS held TEXT DEFAULT '';"
    )
    # The AI first pass from FIOS (scores, the gap, memo, draft plan), kept as
    # an unverified draft until the consultant uses it in the console.
    conn.executescript("CREATE TABLE IF NOT EXISTS first_pass (org_id INTEGER PRIMARY KEY, payload_json TEXT NOT NULL, received_at TEXT NOT NULL, used_at TEXT DEFAULT '');")
    conn.executescript("ALTER TABLE readiness_scores ADD COLUMN IF NOT EXISTS stage TEXT DEFAULT 'FUND';")
    conn.executescript("ALTER TABLE manual_dimensions ADD COLUMN IF NOT EXISTS evidence_json TEXT DEFAULT '{}';")
    # Form 990 Part VI governance fields, added 2026-08-29 alongside
    # parsing.py's governance parsing and scoring.score_governance_from_990().
    # Same table as the financial columns since they come from the same
    # ingested filing/snapshot event.
    conn.executescript("ALTER TABLE financial_snapshots ADD COLUMN IF NOT EXISTS conflict_of_interest_policy BOOLEAN;")
    conn.executescript("ALTER TABLE financial_snapshots ADD COLUMN IF NOT EXISTS whistleblower_policy BOOLEAN;")
    conn.executescript("ALTER TABLE financial_snapshots ADD COLUMN IF NOT EXISTS document_retention_policy BOOLEAN;")
    conn.executescript("ALTER TABLE financial_snapshots ADD COLUMN IF NOT EXISTS form_990_provided_to_board BOOLEAN;")
    conn.executescript("ALTER TABLE financial_snapshots ADD COLUMN IF NOT EXISTS governing_body_voting_members INTEGER;")
    conn.executescript("ALTER TABLE financial_snapshots ADD COLUMN IF NOT EXISTS independent_voting_members INTEGER;")
    conn.commit()
    conn.close()


def now():
    return datetime.datetime.utcnow().isoformat()


def list_tables(conn):
    """Every table in the public schema, for the backup export."""
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY table_name"
    ).fetchall()
    return [r["table_name"] for r in rows]
