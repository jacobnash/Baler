"""
Single-node Baler's one database file (`<data>/baler.db`, SQLite in WAL
mode): history, users, sessions, alarms, saved functions. Opened once per
thread; `Pool.connection()` stands in for psycopg_pool's, so shared code
that does `with pool.connection() as conn:` works unchanged.

Each connection carries `history` (baler.single.history), which
haystack_api._ts() picks over Postgres's timeseries module.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from baler.single import frozen

log = logging.getLogger(__name__)


def _synchronous() -> str:
    v = os.environ.get("BALER_SYNCHRONOUS", "NORMAL").upper()
    if v not in ("NORMAL", "FULL"):
        raise ValueError(f"BALER_SYNCHRONOUS must be NORMAL or FULL, not {v!r}")
    return v


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
-- AUTOINCREMENT: an id is never handed out twice. A staged calc version's points are deleted (calc_versions._drop)
-- while chunks, hot and dirty_log are keyed by the id: a reused id would put one point's readings under another (#425)
CREATE TABLE IF NOT EXISTS points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uri TEXT NOT NULL UNIQUE,
    first_ts INTEGER, last_ts INTEGER,
    last_kind INTEGER, last_v REAL, last_s TEXT,
    unit TEXT, label TEXT
);
-- a point row deleted, or given another id or uri: the uri -> id each connection remembers is out of date
-- (Db.point_ids reads this count before it trusts what it remembers)
CREATE TRIGGER IF NOT EXISTS points_gone AFTER DELETE ON points
    BEGIN INSERT INTO meta (k, v) VALUES ('points_gen', 1) ON CONFLICT (k) DO UPDATE SET v = v + 1; END;
CREATE TRIGGER IF NOT EXISTS points_moved AFTER UPDATE OF id, uri ON points
    BEGIN INSERT INTO meta (k, v) VALUES ('points_gen', 1) ON CONFLICT (k) DO UPDATE SET v = v + 1; END;
-- one point's samples for one week, compressed (baler.single.chunks)
CREATE TABLE IF NOT EXISTS chunks (
    p INTEGER NOT NULL, c0 INTEGER NOT NULL, n INTEGER NOT NULL, t1 INTEGER NOT NULL, b BLOB NOT NULL,
    PRIMARY KEY (p, c0)
) WITHOUT ROWID;
-- recent single samples, folded into chunks by compaction; newer than the
-- chunk on any (p, ts) both hold
CREATE TABLE IF NOT EXISTS hot (
    p INTEGER NOT NULL, ts INTEGER NOT NULL, kind INTEGER NOT NULL, v REAL, s TEXT,
    PRIMARY KEY (p, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, org_id TEXT NOT NULL, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
    role TEXT NOT NULL, display_name TEXT, created_at REAL NOT NULL, disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS revoked_tokens (jti TEXT PRIMARY KEY, expires_at INTEGER);
-- each sign-in's last use (accounts.touch): what the idle limit is measured from, and what an admin can end
CREATE TABLE IF NOT EXISTS sessions (
    jti TEXT PRIMARY KEY, user_id TEXT NOT NULL, started REAL NOT NULL, seen REAL NOT NULL, ip TEXT, expires_at INTEGER);
-- who changed which user, API key, site scope or code grant: before and after, newest KEEP rows (accounts.record)
CREATE TABLE IF NOT EXISTS access_audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, actor TEXT, ip TEXT, event TEXT NOT NULL, target TEXT,
    before TEXT, after TEXT);
-- the rows the trim may drop (accounts.trim_audit): every row but a reading change's, which is kept without limit
CREATE INDEX IF NOT EXISTS access_audit_trimmed ON access_audit (id)
    WHERE event NOT IN ('reading corrected', 'reading deleted', 'stored readings changed');
-- keys Baler signs Windrow commands with (baler.single.command_keys): one live key per (site, instance). The key is
-- in the database file like the session-signing key (meta.jwt_secret) and source passwords; `counter`: the last one
-- signed with it
CREATE TABLE IF NOT EXISTS command_keys (
    kid TEXT PRIMARY KEY, site TEXT NOT NULL, instance TEXT NOT NULL, key TEXT NOT NULL,
    counter INTEGER NOT NULL DEFAULT 0, account TEXT, created_at REAL NOT NULL, created_by TEXT,
    revoked_at REAL, revoked_by TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS command_keys_live ON command_keys (site, instance) WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, jti TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL, created_by TEXT, expires_at INTEGER, revoked_at REAL);
CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, filter TEXT NOT NULL, code TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warning', enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL
);
-- AUTOINCREMENT: alarm rows are deleted (a period rewrite, a back-fill replay) while notify_log, alarm_mutes and
-- finding_occurrences keep the id; a reused id would inherit their notifications, mute and finding (#418)
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY AUTOINCREMENT, rule_id TEXT NOT NULL, point_uri TEXT NOT NULL, message TEXT NOT NULL,
    severity TEXT NOT NULL, opened_at REAL NOT NULL, cleared_at REAL, acked_at REAL, acked_by TEXT,
    UNIQUE (rule_id, point_uri, opened_at)
);
CREATE INDEX IF NOT EXISTS alarms_open ON alarms (cleared_at, opened_at);
-- each rule's last word on each of its points: judged, or not judged and why (an input unknown, a trend too
-- coarse): "not judged" is never shown as clean (alarms.record_judgement, rule-engine audit G6)
CREATE TABLE IF NOT EXISTS rule_judgement (
    rule_id TEXT NOT NULL, point_uri TEXT NOT NULL, judged INTEGER NOT NULL, reason TEXT, detail TEXT,
    share REAL, at REAL NOT NULL, PRIMARY KEY (rule_id, point_uri)
);
-- a point's periods (calc_quality.faults, once per target per run: a full scan before, 54 ms at 435k rows)
CREATE INDEX IF NOT EXISTS alarms_point ON alarms (point_uri, opened_at);
-- a rule's periods still on or cleared after a time (fault_dates.timelines: a findings list's hours, #475)
CREATE INDEX IF NOT EXISTS alarms_rule ON alarms (rule_id, cleared_at);
CREATE TABLE IF NOT EXISTS record_edits (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, entity_uri TEXT NOT NULL, action TEXT NOT NULL,
    user_sub TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS record_edits_uri ON record_edits (entity_uri, ts);
CREATE TABLE IF NOT EXISTS record_templates (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, body TEXT NOT NULL, created REAL NOT NULL, created_by TEXT
);
CREATE TABLE IF NOT EXISTS haystack_pull_checkpoint (point_uri TEXT PRIMARY KEY, last_pulled_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS functions (
    name TEXT PRIMARY KEY, code TEXT NOT NULL, doc TEXT, updated_at REAL NOT NULL, updated_by TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, code TEXT NOT NULL, schedule TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, created_by TEXT, next_run REAL,
    last_start REAL, last_ok INTEGER, last_error TEXT, last_seconds REAL, last_summary TEXT, last_success REAL
);
CREATE TABLE IF NOT EXISTS job_runs (
    id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, started_at REAL NOT NULL, seconds REAL, ok INTEGER NOT NULL,
    error TEXT, summary TEXT
);
CREATE INDEX IF NOT EXISTS job_runs_job ON job_runs (job_id, id);
CREATE TABLE IF NOT EXISTS notify_targets (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL, secret TEXT,
    min_severity TEXT NOT NULL DEFAULT 'warning', delay_min INTEGER NOT NULL DEFAULT 0,
    on_clear INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL,
    last_at REAL, last_ok INTEGER, last_error TEXT
);
CREATE TABLE IF NOT EXISTS haystack_sources (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, username TEXT NOT NULL, password TEXT NOT NULL,
    point_filter TEXT NOT NULL, equip_filter TEXT NOT NULL, since TEXT NOT NULL, schedule TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, next_run REAL, last_start REAL, last_ok INTEGER,
    last_error TEXT, last_seconds REAL, last_summary TEXT
);
CREATE TABLE IF NOT EXISTS dashboards (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL, tiles TEXT NOT NULL, range TEXT NOT NULL,
    created_at REAL NOT NULL, created_by TEXT, updated_at REAL NOT NULL, report_schedule TEXT, report_to TEXT,
    next_report REAL, last_report REAL, last_report_error TEXT
);
CREATE TABLE IF NOT EXISTS tariffs (
    id TEXT PRIMARY KEY, body TEXT NOT NULL, is_default INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS site_tariffs (site_ref TEXT PRIMARY KEY, tariff_id TEXT NOT NULL);
-- the limits a site's programme sets for its baselines' fit (energy.py): a row per change, the newest stands; no
-- limits in it: back to the defaults
CREATE TABLE IF NOT EXISTS baseline_limits (
    id INTEGER PRIMARY KEY AUTOINCREMENT, site_ref TEXT NOT NULL, cv_rmse_pct REAL, nmbe_pct REAL, source TEXT,
    reason TEXT NOT NULL, set_by TEXT, set_at REAL NOT NULL
);
-- days an admin confirmed a building was open and occupied (occupancy.py)
CREATE TABLE IF NOT EXISTS occupancy_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT, site_ref TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    note TEXT NOT NULL, created_by TEXT, created_at REAL NOT NULL
);
-- a site's energy budget for a calendar year (compare.py): kWh, money in the tariff's currency then, or both
CREATE TABLE IF NOT EXISTS site_budgets (
    site_ref TEXT NOT NULL, year INTEGER NOT NULL, kwh REAL, cost REAL, currency TEXT, set_by TEXT, set_at REAL NOT NULL,
    PRIMARY KEY (site_ref, year)
);
CREATE TABLE IF NOT EXISTS weather_sites (
    site_uri TEXT PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL, units TEXT NOT NULL,
    managed INTEGER NOT NULL DEFAULT 1, last_sync REAL, last_ok INTEGER, last_error TEXT, last_samples INTEGER
);
-- calculations (calcs.py): a definition per version; what is stored, by which version; parameter overrides; runs
CREATE TABLE IF NOT EXISTS calcs (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, shape TEXT NOT NULL, version INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, created_by TEXT,
    dirty_seen INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, last_error TEXT
);
CREATE TABLE IF NOT EXISTS calc_versions (
    calc_id INTEGER NOT NULL, version INTEGER NOT NULL, definition TEXT NOT NULL, state TEXT NOT NULL,
    saved_by TEXT, saved_at REAL NOT NULL, note TEXT, PRIMARY KEY (calc_id, version)
);
CREATE TABLE IF NOT EXISTS calc_spans (
    calc_id INTEGER NOT NULL, target TEXT NOT NULL, start_ts REAL NOT NULL, end_ts REAL NOT NULL,
    version INTEGER NOT NULL, params_hash TEXT NOT NULL, PRIMARY KEY (calc_id, target, start_ts)
);
-- a computed point whose history is in question (calcs.state, Baler#414), kept whatever the graph says later.
-- `state`: "mixed", more than one writer's values in one history (two records wrote it, or two names were seen
-- written into it since the upgrade): in no total, ever; an admin can only acknowledge it (acknowledged_*:
-- who, when, why), which stops it being listed as needing attention. "suspected", a script's point whose record
-- holds two names that both spell it (the server before Baler#414 named it by a slug): a rename or two series,
-- which only an admin knows; its figure is shown with a caution until an admin says (decide): "one series" (the
-- caution goes) or two (mixed). `writers`: {uri: name} of the records that wrote it; `names`: the names on its
-- record that spell it; `written`: those of them written into it since the upgrade.
CREATE TABLE IF NOT EXISTS mixed_points (
    point TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'mixed', writers TEXT NOT NULL,
    names TEXT NOT NULL DEFAULT '[]', written TEXT NOT NULL DEFAULT '[]', noted_at REAL NOT NULL,
    acknowledged_at REAL, acknowledged_by TEXT, reason TEXT
);
-- a calc target computed from a point since noted mixed (calcs.state): its values were deleted and its days are
-- computed again from sound inputs; no figure is shown for it until its span reaches `until` again, when the row
-- goes by itself. One that can bind no sound input stays, and says why.
CREATE TABLE IF NOT EXISTS recomputing (
    calc_id INTEGER NOT NULL, target TEXT NOT NULL, point TEXT NOT NULL, source TEXT NOT NULL, until REAL NOT NULL,
    noted_at REAL NOT NULL, PRIMARY KEY (calc_id, target)
);
-- every change to either: memos of what is mixed (calcs.state, outputs_state) are keyed by this count, so a commit
-- of a noting is seen by every thread and process at its next read
CREATE TRIGGER IF NOT EXISTS mixed_ins AFTER INSERT ON mixed_points
    BEGIN INSERT INTO meta (k, v) VALUES ('mixed_gen', 1) ON CONFLICT (k) DO UPDATE SET v = v + 1; END;
CREATE TRIGGER IF NOT EXISTS mixed_upd AFTER UPDATE ON mixed_points
    BEGIN INSERT INTO meta (k, v) VALUES ('mixed_gen', 1) ON CONFLICT (k) DO UPDATE SET v = v + 1; END;
CREATE TRIGGER IF NOT EXISTS mixed_del AFTER DELETE ON mixed_points
    BEGIN INSERT INTO meta (k, v) VALUES ('mixed_gen', 1) ON CONFLICT (k) DO UPDATE SET v = v + 1; END;
CREATE TRIGGER IF NOT EXISTS recomputing_ins AFTER INSERT ON recomputing
    BEGIN INSERT INTO meta (k, v) VALUES ('mixed_gen', 1) ON CONFLICT (k) DO UPDATE SET v = v + 1; END;
CREATE TRIGGER IF NOT EXISTS recomputing_del AFTER DELETE ON recomputing
    BEGIN INSERT INTO meta (k, v) VALUES ('mixed_gen', 1) ON CONFLICT (k) DO UPDATE SET v = v + 1; END;
-- a version's values outside the live outputs (calc_versions.py): `pending`, a saved version computed before it
-- is accepted; `kept`, the version an accept replaced, for a rollback without recomputing
-- the points a periods calc's judgements read (alarms' `reads`) and the validity settings they used, by what it was
-- judged as (calc_periods.judgment_id: live or staged version, code, targets, parameters, validity setting). A set
-- is known once recorded (empty too); none recorded for what it is judged as now is unknown: every point (round 7)
CREATE TABLE IF NOT EXISTS calc_read_sets (
    calc_id INTEGER NOT NULL, ident TEXT NOT NULL, vsets TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (calc_id, ident)
);
CREATE TABLE IF NOT EXISTS calc_read_points (
    calc_id INTEGER NOT NULL, ident TEXT NOT NULL, uri TEXT NOT NULL, PRIMARY KEY (calc_id, ident, uri)
);
DROP TABLE IF EXISTS calc_reads; -- 7c1c584's, by calc alone: an install that had it starts unknown
CREATE TABLE IF NOT EXISTS calc_stage (
    calc_id INTEGER NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
    created_at REAL NOT NULL, ready_at REAL, ended_at REAL, error TEXT, auto_accept INTEGER NOT NULL DEFAULT 0,
    dirty_seen INTEGER NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0, note TEXT,
    PRIMARY KEY (calc_id, version)
);
CREATE TABLE IF NOT EXISTS calc_accepting (
    calc_id INTEGER PRIMARY KEY, version INTEGER NOT NULL, replaced INTEGER NOT NULL, started_at REAL NOT NULL
); -- an accept that stopped part way (Baler#414): its calc is not run live until it is accepted again
CREATE TABLE IF NOT EXISTS calc_stage_spans (
    calc_id INTEGER NOT NULL, version INTEGER NOT NULL, target TEXT NOT NULL, start_ts REAL NOT NULL,
    end_ts REAL NOT NULL, params_hash TEXT NOT NULL DEFAULT '', PRIMARY KEY (calc_id, version, target)
);
CREATE TABLE IF NOT EXISTS calc_stage_periods (
    calc_id INTEGER NOT NULL, version INTEGER NOT NULL, point_uri TEXT NOT NULL, opened_at REAL NOT NULL,
    cleared_at REAL, message TEXT
);
CREATE INDEX IF NOT EXISTS calc_stage_periods_at ON calc_stage_periods (calc_id, version, point_uri, opened_at);
CREATE TABLE IF NOT EXISTS calc_params (
    calc_id INTEGER NOT NULL, param TEXT NOT NULL, scope TEXT NOT NULL, scope_ref TEXT NOT NULL, value TEXT NOT NULL,
    who TEXT, at REAL NOT NULL, reason TEXT, PRIMARY KEY (calc_id, param, scope, scope_ref)
);
-- every override set or cleared: before and after (JSON; null when there was none, or it was cleared)
CREATE TABLE IF NOT EXISTS calc_params_audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, calc_id INTEGER NOT NULL, param TEXT NOT NULL, scope TEXT NOT NULL,
    scope_ref TEXT NOT NULL, before TEXT, after TEXT, who TEXT, reason TEXT, targets INTEGER
);
-- history written at or before a point's newest sample, or deleted: calcs recompute from there (append-only;
-- each calc keeps the last id it has read, calcs.dirty_seen; rows every calc has read are pruned)
-- AUTOINCREMENT: an id is never handed out twice, even after the newest rows are deleted (pruning, a staged
-- version's rows dropped); a reused id at or below a calc's dirty_seen was never read (Dec 23)
CREATE TABLE IF NOT EXISTS dirty_log (id INTEGER PRIMARY KEY AUTOINCREMENT, p INTEGER NOT NULL, from_ms INTEGER NOT NULL, to_ms INTEGER);
CREATE TABLE IF NOT EXISTS calc_quality (
    uri TEXT NOT NULL, ts INTEGER NOT NULL, cov REAL, ok INTEGER, n INTEGER, PRIMARY KEY (uri, ts)
);
-- calc_checks, calc_failed and calc_runs: AUTOINCREMENT, an id is never handed out twice. A deleted calc's records
-- wait in calc_trash under their ids and come back with them on restore; a reused id would block it (#426)
CREATE TABLE IF NOT EXISTS calc_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, calc_id INTEGER NOT NULL, target TEXT NOT NULL, at REAL NOT NULL, auto INTEGER NOT NULL,
    compared INTEGER NOT NULL, differences INTEGER NOT NULL, first_ms INTEGER, last_ms INTEGER, max_diff REAL,
    repaired INTEGER NOT NULL DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS calc_trash (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, deleted_at REAL NOT NULL, deleted_by TEXT, reason TEXT,
    forced TEXT, rows TEXT, purged_at REAL
);
-- steps a calc could not judge (calc_failed.py): an exception (kind 'error') or no data to judge (kind 'absent'),
-- against the calc, its version (stage 1: a version computed beside the live one), target and time
CREATE TABLE IF NOT EXISTS calc_failed (
    id INTEGER PRIMARY KEY AUTOINCREMENT, calc_id INTEGER NOT NULL, version INTEGER NOT NULL, stage INTEGER NOT NULL DEFAULT 0,
    target TEXT NOT NULL, kind TEXT NOT NULL, from_ts REAL NOT NULL, to_ts REAL NOT NULL, steps INTEGER NOT NULL,
    error TEXT NOT NULL, first_at REAL NOT NULL, last_at REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS calc_failed_at ON calc_failed (calc_id, version, stage, target, from_ts);
-- every rule's run history (unit_health.record_run, #403): spans of runs with one outcome, a run every so often
-- (its `window`: how long one run vouches for). target '*': the rule's run as a whole (error NULL: clean); a point or
-- equipment URI: a span of runs that could not check that target (error: why). data = 1: time the calcs engine
-- found it could not judge (calc_failed: a step that raised), the time itself. What a fix's clear days are judged by
CREATE TABLE IF NOT EXISTS rule_runs (
    key TEXT NOT NULL, target TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, error TEXT,
    window REAL NOT NULL, data INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS rule_runs_at ON rule_runs (key, target, start);
-- the targets a calc could not check (calc_unchecked.py, #404): a point or equipment URI, or '*' for a run that failed
-- as a whole (every target); read only through calc_unchecked.unchecked_targets
CREATE TABLE IF NOT EXISTS calc_unchecked (
    calc_id INTEGER NOT NULL, version INTEGER NOT NULL, target TEXT NOT NULL, at REAL NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY (calc_id, target)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS calc_audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, calc_id INTEGER NOT NULL, action TEXT NOT NULL, who TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS calc_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, calc_id INTEGER NOT NULL, version INTEGER NOT NULL, started_at REAL NOT NULL,
    seconds REAL, targets INTEGER, rows INTEGER, ok INTEGER, error TEXT
);
-- each budgeted pass of the calcs engine: did it run out of time, and how many calcs it left (calc_status)
-- a full run of a calc the engine had judged not due that found something to compute (calc_due): an engine error
CREATE TABLE IF NOT EXISTS calc_engine_errors (
    id INTEGER PRIMARY KEY, at REAL NOT NULL, calc_id INTEGER NOT NULL, version INTEGER, kind TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS calc_passes (
    id INTEGER PRIMARY KEY, at REAL NOT NULL, lane TEXT NOT NULL, budget_s REAL NOT NULL, seconds REAL NOT NULL,
    ran INTEGER NOT NULL, deferred INTEGER NOT NULL
);
-- a period (an alarm row) muted by an operator: not notified until `until`, then it ends on its own (mutes.py)
CREATE TABLE IF NOT EXISTS alarm_mutes (
    id INTEGER PRIMARY KEY, alarm_id INTEGER NOT NULL, who TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL,
    until REAL NOT NULL, ended_at REAL, ended_by TEXT
);
CREATE INDEX IF NOT EXISTS alarm_mutes_alarm ON alarm_mutes (alarm_id, until);
-- the health and safety check (health_safety.decide): whether a rule's text is an energy-saving rule's, per
-- reference-set version: equivalent, not_equivalent or undecided (a failure, retried at next_at), with why
CREATE TABLE IF NOT EXISTS hs_decisions (
    rule_hash TEXT NOT NULL, refs TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL, rule TEXT NOT NULL,
    at REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0, next_at REAL, PRIMARY KEY (rule_hash, refs)
);
CREATE TABLE IF NOT EXISTS notify_log (
    alarm_id INTEGER NOT NULL, target_id TEXT NOT NULL, event TEXT NOT NULL, at REAL NOT NULL,
    ok INTEGER NOT NULL, error TEXT, PRIMARY KEY (alarm_id, target_id, event)
);
-- findings (findings.py): one per equipment and rule, numbered per site, never deleted; what was judged with is
-- in finding_snapshots and what happened in finding_events, both append-only (the triggers refuse the rest)
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY, site TEXT NOT NULL, number INTEGER NOT NULL, kind TEXT NOT NULL, rule_id TEXT,
    subject TEXT NOT NULL, title TEXT NOT NULL, equip_dis TEXT, location TEXT, class TEXT NOT NULL,
    state TEXT NOT NULL, snooze_until REAL, owner_name TEXT, owner_email TEXT, owner_phone TEXT, due_at REAL,
    action TEXT, measure TEXT, correction TEXT, wontfix_reason TEXT, work_order TEXT,
    first_seen REAL NOT NULL, last_seen REAL NOT NULL, occurring INTEGER NOT NULL DEFAULT 0,
    occurrences INTEGER NOT NULL DEFAULT 0, recurrences INTEGER NOT NULL DEFAULT 0, silent INTEGER NOT NULL DEFAULT 0,
    fixed_at REAL, fixed_by TEXT, check_state TEXT, verified_at REAL, verified_by TEXT,
    created_at REAL NOT NULL, created_by TEXT, updated_at REAL NOT NULL, UNIQUE (site, number)
);
CREATE UNIQUE INDEX IF NOT EXISTS findings_one ON findings (rule_id, subject) WHERE kind != 'manual';
-- #396: when a replay (alarms.backfill) that stopped at `end` finished, with the switch-on that ran it (a rule
-- pack's, or a site's catch-up: site, its uri; '' for every site): a period still on at its end is the live fault
-- the rule opens by then. (replays: its first form, one finish for every site, never released)
DROP TABLE IF EXISTS replays;
CREATE TABLE IF NOT EXISTS replay_runs (
    rule_id TEXT NOT NULL, site TEXT NOT NULL, end REAL NOT NULL, done REAL NOT NULL, took REAL,
    PRIMARY KEY (rule_id, site, end)
);
CREATE TABLE IF NOT EXISTS finding_occurrences (
    finding_id INTEGER NOT NULL, alarm_id INTEGER NOT NULL, point_uri TEXT NOT NULL, opened_at REAL NOT NULL,
    seen_at REAL NOT NULL, PRIMARY KEY (finding_id, alarm_id)
);
CREATE TABLE IF NOT EXISTS finding_events (
    id INTEGER PRIMARY KEY, finding_id INTEGER NOT NULL, at REAL NOT NULL, who TEXT NOT NULL, who_kind TEXT NOT NULL,
    action TEXT NOT NULL, from_state TEXT, to_state TEXT, note TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS finding_events_f ON finding_events (finding_id, at);
-- a hand-off link to one finding: only the SHA-256 of its token is kept (findings_handoff)
CREATE TABLE IF NOT EXISTS finding_links (
    id INTEGER PRIMARY KEY, finding_id INTEGER NOT NULL, token_hash TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    email TEXT, issued_by TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL,
    revoked_by TEXT, last_used_at REAL
);
-- the note one shift leaves the next, per site (findings_morning); dismissed, it stays in the site's history
CREATE TABLE IF NOT EXISTS shift_notes (
    id INTEGER PRIMARY KEY, site TEXT NOT NULL, text TEXT NOT NULL, who TEXT NOT NULL, at REAL NOT NULL,
    done TEXT, dismissed_at REAL, dismissed_by TEXT
);
-- why a point went outside its limits and what was done (evidence.py): evidence, so only ever added to
CREATE TABLE IF NOT EXISTS excursion_notes (
    id INTEGER PRIMARY KEY, point_uri TEXT NOT NULL, at_ms INTEGER NOT NULL, cause TEXT NOT NULL, action TEXT,
    who TEXT NOT NULL, noted_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS excursion_notes_p ON excursion_notes (point_uri, at_ms);
CREATE TRIGGER IF NOT EXISTS excursion_notes_kept BEFORE DELETE ON excursion_notes
    BEGIN SELECT RAISE(ABORT, 'excursion notes are append-only'); END;
CREATE TRIGGER IF NOT EXISTS excursion_notes_fixed BEFORE UPDATE ON excursion_notes
    BEGIN SELECT RAISE(ABORT, 'excursion notes are append-only'); END;
-- the firm's logo printed on the findings-log PDF (findings_pdf): one, set by an admin
CREATE TABLE IF NOT EXISTS report_logo (
    id INTEGER PRIMARY KEY CHECK (id = 1), png BLOB NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
    rgb BLOB NOT NULL, set_by TEXT NOT NULL, set_at REAL NOT NULL
);
-- each person's last look at a site's morning view: "since last shift" reads it
CREATE TABLE IF NOT EXISTS morning_visits (
    site TEXT NOT NULL, who TEXT NOT NULL, role TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (site, who)
);
CREATE TRIGGER IF NOT EXISTS findings_kept BEFORE DELETE ON findings
    BEGIN SELECT RAISE(ABORT, 'a finding is never deleted'); END;
CREATE TRIGGER IF NOT EXISTS finding_events_kept BEFORE DELETE ON finding_events
    BEGIN SELECT RAISE(ABORT, 'finding history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS finding_events_fixed BEFORE UPDATE ON finding_events
    BEGIN SELECT RAISE(ABORT, 'finding history is append-only'); END;
-- INSERT OR REPLACE deletes the row it conflicts with without firing a DELETE trigger: refuse it up front
CREATE TRIGGER IF NOT EXISTS finding_events_not_replaced BEFORE INSERT ON finding_events
    WHEN EXISTS (SELECT 1 FROM finding_events WHERE id = NEW.id)
    BEGIN SELECT RAISE(ABORT, 'finding history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS findings_not_replaced BEFORE INSERT ON findings
    WHEN EXISTS (SELECT 1 FROM findings WHERE id = NEW.id OR (site = NEW.site AND number = NEW.number)
                 OR (NEW.kind != 'manual' AND kind != 'manual' AND rule_id = NEW.rule_id AND subject = NEW.subject))
    BEGIN SELECT RAISE(ABORT, 'a finding is never replaced'); END;
-- what a finding is (its number, site, rule, subject, created) never changes after it is raised. Its first seen
-- only ever moves earlier (#396: a period found in stored history later shows the fault began before). Its rule
-- changes only to follow its pack rule: the rule it was raised by is deleted and that pack rule switched on again
-- (another row, another id; findings._adopt)
DROP TRIGGER IF EXISTS findings_identity;
DROP TRIGGER IF EXISTS findings_identity_v2;
DROP TRIGGER IF EXISTS findings_identity_v3;
CREATE TRIGGER IF NOT EXISTS findings_identity_v4 BEFORE UPDATE OF id, site, number, kind, subject,
    created_at, created_by ON findings
    BEGIN SELECT RAISE(ABORT, 'what a finding is never changes'); END;
CREATE TRIGGER IF NOT EXISTS findings_rule BEFORE UPDATE OF rule_id ON findings
    WHEN NEW.rule_id IS NOT OLD.rule_id AND (OLD.pack_rule IS NULL OR NEW.rule_id IS NULL
         OR EXISTS (SELECT 1 FROM rules WHERE id = OLD.rule_id)
         OR NOT EXISTS (SELECT 1 FROM rules WHERE id = NEW.rule_id AND pack_rule = OLD.pack_rule))
    BEGIN SELECT RAISE(ABORT, 'what a finding is never changes'); END;
CREATE TRIGGER IF NOT EXISTS findings_first_seen BEFORE UPDATE OF first_seen ON findings
    WHEN NEW.first_seen IS NULL OR NEW.first_seen <= 0 OR NEW.first_seen > OLD.first_seen
    BEGIN SELECT RAISE(ABORT, 'what a finding is never changes'); END;
""" + frozen.ddl("finding_snapshots", "finding_id")  # frozen evidence: append-only, checksummed


def locked(exc: BaseException) -> bool:
    """Whether `exc` is SQLite refusing a write because another connection holds the lock (its busy timeout ran
    out): the one test callers outside this module use, so none of them imports sqlite3."""
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in str(exc) or "busy" in str(exc))


def failed(exc: BaseException, operational: bool = False) -> bool:
    """Whether `exc` is SQLite's at all (locked, full disk, damaged file ...); `operational`: only what the database's
    surroundings caused, as its lock or its disk. For a write that gives way whatever stopped it."""
    return isinstance(exc, sqlite3.OperationalError if operational else sqlite3.Error)


# #396: the rows a rule finding held before its rows said how each was counted. They add up to its counts (every
# row was counted once, in occurrences or, once it was won't-fix, in silent), so the newest `silent` rows were the
# silent ones, the newest of the rest its `recurrences` (a recurrence comes after a fix), the next `occurrences -
# recurrences` counted, any older beyond those none: findings._recount then gives every finding its counts as
# they were. A row folded into another is none. Not-reporting items keep their counts (findings._recount)
COUNTED_FILL = """
UPDATE finding_occurrences SET counted = CASE WHEN x.folded THEN 'none' WHEN x.rn <= x.silent THEN 'silent'
    WHEN x.rn <= x.silent + x.rec THEN 'recurrence' WHEN x.rn <= x.silent + x.occ THEN 'counted' ELSE 'none' END
FROM (SELECT o.rowid AS rid, o.folded_into IS NOT NULL AS folded, f.silent, f.recurrences AS rec,
             f.occurrences AS occ, row_number() OVER (PARTITION BY o.finding_id, o.folded_into IS NULL
                                                       ORDER BY o.seen_at DESC, o.opened_at DESC, o.alarm_id DESC) AS rn
      FROM finding_occurrences o JOIN findings f ON f.id = o.finding_id) x
WHERE finding_occurrences.rowid = x.rid AND finding_occurrences.counted IS NULL
"""


def cache_kb() -> int:
    """Each connection's SQLite page cache, in KiB: BALER_SQLITE_CACHE_MB (default 64). A connection keeps its
    cache until it closes and the pool keeps up to Pool.MAX_IDLE of them, so a busy server can hold this
    times 16 (and more while more are lent), however many calcs it has: measured on the rig, 44-145 MB
    of the server's SQLite heap at 64 (results/calc-memory-scaling.md)."""
    mb = float(os.environ.get("BALER_SQLITE_CACHE_MB") or 64)
    return max(1024, int(mb * 1024))  # at least 1 MB


class Db:
    """One SQLite connection, psycopg-ish where shared code needs it."""

    def __init__(self, path: str):
        from baler.single import history

        self.path = str(path)  # which database: history.OUTPUTS is kept per database
        self.sql = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self.sql.execute("PRAGMA journal_mode=WAL")
        # NORMAL (default): an acknowledged write survives a crash of the process, not
        # necessarily a power cut. FULL also survives power loss, at an fsync per commit.
        self.sql.execute(f"PRAGMA synchronous={_synchronous()}")
        self.sql.execute("PRAGMA busy_timeout=30000")
        self.sql.execute(f"PRAGMA cache_size=-{cache_kb()}")  # the page cache: per connection, so up to Pool.MAX_IDLE of it
        self.history = history
        self._point_ids: dict[str, int] = {}
        self._points_gen = None  # meta.points_gen when _point_ids was last known good (point_ids)
        self._depth = 0

    def execute(self, sql: str, params=()):
        return self.sql.execute(sql, params)

    def executemany(self, sql: str, rows):
        return self.sql.executemany(sql, rows)

    @contextmanager
    def transaction(self):
        """One transaction; inside another, a savepoint (so a step can be all-or-nothing within a larger one)."""
        if self._depth:
            name = f"sp{self._depth}"
            self.sql.execute(f"SAVEPOINT {name}")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._point_ids.clear()  # a point made inside was never made: forgotten first, whatever follows
                if self.sql.in_transaction:  # not when SQLite rolled it all back itself (disk full, I/O error)
                    self.sql.execute(f"ROLLBACK TO {name}")
                    self.sql.execute(f"RELEASE {name}")
                raise
            finally:
                self._depth -= 1
            self._release(f"RELEASE {name}")
            return
        self.sql.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield self
        except BaseException:
            self._point_ids.clear()  # a point made inside was never made: forgotten first, whatever follows
            if self.sql.in_transaction:  # SQLite may have rolled it back itself (disk full, I/O error): the error
                self.sql.execute("ROLLBACK")  # that did it is the one raised, never "no transaction is active"
            raise
        finally:
            self._depth = 0
        self._release("COMMIT")

    def _release(self, sql: str) -> None:
        """COMMIT or RELEASE: one that fails leaves nothing made inside remembered (#425)."""
        try:
            self.sql.execute(sql)
        except BaseException:
            self._point_ids.clear()
            raise

    def point_ids(self, uris, create: bool = False) -> dict[str, int]:
        """uri -> integer point id, remembered per connection for as long as no point row has been deleted or
        renamed by anyone (meta.points_gen, counted by the points_gone and points_moved triggers; read before the
        ids are, so what is remembered is never newer than the count it is held against) and nothing this
        connection did was rolled back. A uri whose point is gone is looked up again: absent, or made again under
        a new id with `create`, never the id it had (#425)."""
        gen = self.sql.execute("SELECT v FROM meta WHERE k = 'points_gen'").fetchone()
        if gen != self._points_gen:
            self._point_ids.clear()
            self._points_gen = gen
        out, missing = {}, []
        for u in uris:
            pid = self._point_ids.get(u)
            if pid is None:
                missing.append(u)
            else:
                out[u] = pid
        for i in range(0, len(missing), 500):
            part = missing[i:i + 500]
            if create:
                self.sql.executemany("INSERT OR IGNORE INTO points (uri) VALUES (?)", [(u,) for u in part])
            q = f"SELECT uri, id FROM points WHERE uri IN ({','.join('?' * len(part))})"
            for uri, pid in self.sql.execute(q, part):
                self._point_ids[uri] = pid
                out[uri] = pid
        return out


# any change to a rule's code but the pack upgrade's own (which sets pack_upgraded_at in the same UPDATE) is a
# person's edit: rule_packs.upgrade_installed leaves such a rule alone (review round 2, item 2)
RULES_CODE_EDITED = """
CREATE TRIGGER IF NOT EXISTS rules_code_edited AFTER UPDATE OF code ON rules
WHEN NEW.code IS NOT OLD.code AND NEW.pack_upgraded_at IS OLD.pack_upgraded_at
BEGIN UPDATE rules SET code_edited_at = (julianday('now') - 2440587.5) * 86400.0 WHERE id = NEW.id; END
"""

# #475: anything that changes what a rule finds (its code, filter, form, lookback, switching it on, moving it to or
# from a periods calc): its next run is the first of what it is now (fault_dates.decide_live)
RULES_VERDICT_CHANGED = """
CREATE TRIGGER IF NOT EXISTS rules_verdict_changed AFTER UPDATE OF code, filter, form, lookback_min, enabled, calc_id
ON rules WHEN NEW.code IS NOT OLD.code OR NEW.filter IS NOT OLD.filter OR NEW.form IS NOT OLD.form OR
NEW.lookback_min IS NOT OLD.lookback_min OR (NEW.enabled AND NOT OLD.enabled) OR NEW.calc_id IS NOT OLD.calc_id
BEGIN UPDATE rules SET verdict_at = (julianday('now') - 2440587.5) * 86400.0 WHERE id = NEW.id; END
"""

# the periods whose start's answer is not stored yet (fault_dates.fill, at each start and sync): found without a scan
ALARMS_UNDECIDED = "CREATE INDEX IF NOT EXISTS alarms_undecided ON alarms (id) WHERE start_known IS NULL"

# (table, column, declaration): ALTERed into a database made before the column existed
COLUMNS_ADDED = [
    # whether a fault period's inputs were valid when it was judged (OP-1): 1 or 0, written once, and why
    # (baler.single.fault_validity); NULL until it is written
    ("alarms", "inputs_valid", "INTEGER"),
    ("alarms", "inputs_why", "TEXT"),
    # a period judged on stale data whose fault goes on once its inputs are valid is split there (OP-1): the
    # stale part closed with cleared_why 'split' (not a clear), the valid part `continues` it (fault_validity)
    ("alarms", "cleared_why", "TEXT"),
    ("alarms", "continues", "INTEGER"),
    # one audit trail per calc (A10/B8): the version it concerns, before and after, and why
    ("calc_audit", "version", "INTEGER"),
    ("calc_audit", "before", "TEXT"),
    ("calc_audit", "after", "TEXT"),
    ("calc_audit", "reason", "TEXT"),
    ("calc_failed", "tries", "INTEGER NOT NULL DEFAULT 0"),  # retries asked for a span not judged (calc_failed)
    ("calcs", "inputs_sig", "TEXT"),  # its points and which have readings: a change retries what failed
    # sessions issued before this (a password, role or disabled change) are no longer good (SingleAccounts.revoked)
    ("users", "tokens_after", "REAL NOT NULL DEFAULT 0"),
    # a one-time password an admin handed over: its sessions may only replace it (accounts.MUST_CHANGE_ALLOWED)
    ("users", "must_change", "INTEGER NOT NULL DEFAULT 0"),
    # when the password was set (sign_in.password_days); NULL: before this was kept, so the account's age stands in
    ("users", "password_at", "REAL"),
    # the sites a viewer or operator is limited to (JSON list of site URIs); NULL: every site (baler.single.access)
    ("users", "sites", "TEXT"),
    # the user an API key was made for: it takes that user's sites, and stops when the user can't sign in
    ("api_keys", "user_id", "TEXT"),
    # the sites a key was given when it was made (#596): a JSON list of site URIs, or "all" (JSON text). NULL: a key
    # made before this, which reaches what it did: its user's sites, or every site when it has no user
    ("api_keys", "sites", "TEXT"),
    # saving code (calc expressions, rule code, saved functions, jobs) is its own grant for admins (item 8a)
    ("users", "code", "INTEGER NOT NULL DEFAULT 0"),
    ("rules", "cost_per_hour", "REAL"),  # what an hour of this fault costs (fault history, baler.single.faults)
    ("alarms", "backfilled", "INTEGER NOT NULL DEFAULT 0"),
    # #396: a period found in stored history (a rule pack's replay) ends here; its back-filled alarm row is replaced
    # by the next replay, so the occurrence keeps its own end. NULL: a live occurrence, its end is its alarm's
    ("finding_occurrences", "ended", "REAL"),
    # #396: the rule pack entry a finding's rule was switched on from: the rule deleted and switched on again
    # (another row, another id) adds to the same finding, never a second one for the same fault
    ("findings", "pack_rule", "TEXT"),
    # #396: an occurrence found in stored history that was still on where its replay stopped (alarms.REPLAY_END)
    ("finding_occurrences", "to_end", "INTEGER NOT NULL DEFAULT 0"),
    # #406: a finding closed as won't fix, duplicate: the finding (its id, the same site) it duplicates. NULL: not one
    ("findings", "duplicate_of", "INTEGER"),
    # #396: the occurrence row this one is part of (one fault: a live fault going on from a period found in
    # history, or periods a wider one bridged); NULL: an occurrence of its own, counted
    ("finding_occurrences", "folded_into", "INTEGER"),
    # #396: how the occurrence is counted: counted, silent (won't-fix), recurrence, or none (part of another);
    # findings._recount sets a rule finding's counts from these. Filled for the rows already there: COUNTED_FILL
    ("finding_occurrences", "counted", "TEXT"),
    ("replay_runs", "took", "REAL"),  # #396: how long the replay took, from when its end was the present
    ("replay_runs", "start", "REAL"),  # #622: where the replay began judging; NULL: not known (a switch-on's)
    ("rules", "form", "TEXT"),  # window (code on the last hour) or frame (one expression over any period)
    ("rules", "lookback_min", "INTEGER"),  # a frame rule's history before each moment (held, rolling windows)
    ("rules", "pack_rule", "TEXT"),  # the rule pack entry it was switched on from (baler.single.rule_packs)
    ("rules", "description", "TEXT"),  # from a rule replayed over history: never notified
    ("calcs", "dirty_seen", "INTEGER NOT NULL DEFAULT 0"),  # calculations step 2: the engine's bookkeeping
    ("calcs", "failures", "INTEGER NOT NULL DEFAULT 0"),
    ("calcs", "last_error", "TEXT"),
    ("dirty_log", "to_ms", "INTEGER"),
    ("dirty_log", "mask", "INTEGER NOT NULL DEFAULT 0"),  # a sensor-health period changed (calc_quality)
    ("calcs", "last_run_at", "REAL"),        # lanes, budget and refresh
    ("calcs", "behind", "INTEGER NOT NULL DEFAULT 0"),
    ("calcs", "cost", "TEXT"),
    ("calcs", "wake", "INTEGER NOT NULL DEFAULT 0"),  # bumped with a change that makes the calc due (calc_due)
    ("calc_runs", "catchup", "INTEGER NOT NULL DEFAULT 0"),  # a backfill: not what the calc costs a pass
    # #475: whether a period's opened_at is when its fault began (1: "since") or only when it was found (0:
    # "found"), and why: decided once, when it is stored, never again (fault_dates.decide; NULL: not decided yet,
    # read as found, decided by fault_dates.fill at the next start or by findings.sync)
    ("alarms", "opened_why", "TEXT"),
    ("alarms", "start_known", "INTEGER"),
    ("alarms", "calc_id", "INTEGER"),   # rules on the engine: the periods calc whose stored period this is
    ("alarms", "version", "INTEGER"),   # and the calc version that found it
    ("rules", "calc_id", "INTEGER"),    # a rule moved to a periods calc: the calc runs it, the rules loop doesn't
    # the rules loop's record of each rule's last run (unit_health: a unit is judged only by a rule that ran)
    ("rules", "last_run_at", "REAL"),
    ("rules", "last_error", "TEXT"),
    ("rule_runs", "data", "INTEGER NOT NULL DEFAULT 0"),  # a database the first rule_runs (71e2105) made
    # rule_packs.upgrade_installed: when a pack rule was brought up to the pack's code (once), and when a person
    # last changed its code (the rules_code_edited trigger): a deliberate edit back to an old form is theirs
    ("rules", "pack_upgraded_at", "REAL"),
    ("rules", "code_edited_at", "REAL"),
    # #475: when anything that changes its verdict last changed (rules_verdict_changed): its first run after is
    # its current code's first, which finds a fault, never sees it begin
    ("rules", "verdict_at", "REAL"),
    # Haystack sources (sources.py): a station's own certificate accepted by an admin (SHA-256, pinned), the
    # re-read before each point's checkpoint (s; NULL: BALER_PULL_OVERLAP_S) and the daily re-check's days
    ("haystack_sources", "tls_pin", "TEXT"),
    ("haystack_sources", "overlap_s", "INTEGER"),
    ("haystack_sources", "recheck_days", "INTEGER"),
    # frozen evidence: the finding_events row that produced each snapshot (findings.snapshots checks it). The rows
    # stored before it have none: the migration records where they end (meta snapshot_links_from)
    ("finding_snapshots", "event_id", "INTEGER"),
    # #531: what a link holder answered other than "fixed" (not a fault, by design, bad sensor or data), awaiting the
    # site's confirmation, or the site's rejection of it (JSON; findings_handoff.claim). NULL: no such answer
    ("finding_links", "claim", "TEXT"),
]


def _grant_code_to_existing_admins(sql) -> None:
    """Once, when an install from before the code grant opens: its admins could save code, so they keep that.
    Each one is in the access audit as granted by the upgrade; an admin can take it away under Users."""
    rows = sql.execute("SELECT id, email FROM users WHERE role = 'admin'").fetchall()
    sql.execute("UPDATE users SET code = 1 WHERE role = 'admin'")
    for _uid, email in rows:
        sql.execute("INSERT INTO access_audit (ts, actor, ip, event, target, before, after) VALUES (?,?,?,?,?,?,?)",
                    (time.time(), "upgrade", None, "code granted", email, json.dumps({"code": False}),
                     json.dumps({"code": True})))


# a CREATE statement's tokens: a comment, a string, a quoted name, a word, or one other character
_SQL_TOKEN = re.compile(r"""--[^\n]*|/\*.*?(?:\*/|\Z)|'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\]|\w+|\S""", re.DOTALL)


def _create_table_parts(sql: str, column: str) -> tuple[tuple[int, int], int, bool] | None:
    """Read from a CREATE TABLE statement's own text, by its tokens (never a search of the text: a comment, a
    default or a name may hold any words): where the table's name is (start, end), where AUTOINCREMENT belongs
    in `column`'s definition (after its PRIMARY KEY, its ASC and its ON CONFLICT clause), and whether it is
    already there. None when `column` has no PRIMARY KEY in its own definition (a table constraint has no
    AUTOINCREMENT)."""
    toks = [(m.group(), m.start(), m.end()) for m in _SQL_TOKEN.finditer(sql) if not m.group().startswith(("--", "/*"))]
    toks += [("", len(sql), len(sql))] * 4  # looking ahead never runs off the end
    words = [t[0].upper() for t in toks]
    if "(" not in words[1:]:
        return None
    i = words.index("(", 1)
    name = (toks[i - 1][1], toks[i - 1][2])
    want, depth, first = column.lower(), 1, True  # first: the next token starts a column or a table constraint
    j = i + 1
    while depth and j < len(toks) - 4:
        t = toks[j][0]
        mine = depth == 1 and first and (t[1:-1] if t[0] in "\"`[" else t).lower() == want
        first = depth == 1 and t == ","
        depth += (t == "(") - (t == ")")
        j += 1
        while mine and depth and not (depth == 1 and toks[j][0] == ","):  # this column's definition, to its comma
            if depth == 1 and words[j] == "PRIMARY" and words[j + 1] == "KEY":
                j += 1
                if words[j + 1] in ("ASC", "DESC"):
                    j += 1
                if words[j + 1] == "ON" and words[j + 2] == "CONFLICT":
                    j += 3
                return name, toks[j][2], words[j + 1] == "AUTOINCREMENT"
            depth += (toks[j][0] == "(") - (toks[j][0] == ")")
            j += 1
        if mine:
            return None
    return None


def _autoincrement(conn, table: str, held: list[str]) -> None:
    """Once, on a file from before `table` had AUTOINCREMENT: the table rebuilt with it, in one transaction (a crash
    leaves the file as it was, or done), every column, row, constraint, index and trigger kept, and its sequence
    started past the largest id the table or any of `held` holds (`held`: a SELECT of one number, or a function of
    the connection that returns one, for each other place an id of this table is stored), so no new row takes an id that still means an old one. Whether it is
    done is read from the table's own definition (_create_table_parts). What it cannot carry over (a view, or
    another table's trigger, that reads the table) stops it with the file unchanged."""
    def plan():
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        if row is None:
            return None
        key = [r for r in conn.execute(f'PRAGMA table_info("{table}")') if r[5]]
        parts = _create_table_parts(row[0], key[0][1]) if len(key) == 1 and key[0][2].upper() == "INTEGER" else None
        if parts is None:
            raise RuntimeError(f"{table}: cannot make its ids never reused: no column of it is declared INTEGER "
                               f"PRIMARY KEY in the column's own definition. Nothing was changed. It is:\n{row[0]}")
        return None if parts[2] else (row[0], *parts[:2])

    if plan() is None:
        return
    with conn.transaction():
        got = plan()
        if got is None:  # another process opening the same file did it first
            return
        sql, (n0, n1), at = got
        new = f"{table}__autoincrement"
        if conn.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise RuntimeError(f"{table}: cannot rebuild it with foreign keys enforced on this connection (dropping "
                               "the old table would delete through them). Nothing was changed")
        try:
            kept = conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('index', 'trigger') "
                                "AND sql IS NOT NULL ORDER BY type, name", (table,)).fetchall()
            cols = ", ".join(f'"{r[1]}"' for r in conn.execute(f'PRAGMA table_info("{table}")'))
            rows = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            assert n1 <= at
            conn.execute(sql[:n0] + f'"{new}"' + sql[n1:at] + " AUTOINCREMENT" + sql[at:])
            conn.execute(f'INSERT INTO "{new}" ({cols}) SELECT {cols} FROM "{table}"')
            # SQLite's own sequence row for the copy, read under the copy's name (a row left under the old name is
            # not it): once the copy holds a row SQLite keeps exactly one, the proof it treats the table as
            # AUTOINCREMENT. An empty copy proves nothing either way: SQLite may write one (seq 0, as 3.45 does)
            own = conn.execute("SELECT count(*) FROM sqlite_sequence WHERE name = ?", (new,)).fetchone()[0]
            conn.execute(f'DROP TABLE "{table}"')
            conn.execute(f'ALTER TABLE "{new}" RENAME TO "{table}"')  # refuses while a view or trigger reads the table
            for (ddl,) in kept:
                conn.execute(ddl)
            seq = max((q(conn) if callable(q) else conn.execute(q).fetchone()[0]) or 0
                      for q in [f'SELECT max(rowid) FROM "{table}"', *held])
            if conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] != rows or \
                    (own != 1 if rows else own > 1) or plan() is not None:
                raise sqlite3.DatabaseError("the rebuilt table is not what was asked for")
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, seq))
        except sqlite3.Error as exc:
            raise RuntimeError(f"{table}: could not be rebuilt so that its ids are never reused ({exc}). Nothing was "
                               "changed. If a view or another table's trigger reads it, drop that, start Baler, "
                               "and create it again") from exc


def _points_autoincrement(conn) -> None:
    """Once, on a file from before #425: `points` rebuilt with AUTOINCREMENT (_autoincrement), its sequence started
    past every point id stored anywhere: points itself, and chunks, hot and dirty_log, which are keyed by it (the
    only places a point id is kept: everything else names a point by its uri). History is not read through or
    rewritten: the largest p of chunks and hot is the end of their primary key."""
    _autoincrement(conn, "points", ["SELECT max(p) FROM chunks", "SELECT max(p) FROM hot", "SELECT max(p) FROM dirty_log",
                                    "SELECT seq FROM sqlite_sequence WHERE name = 'points'"])


# a calc's records with an id of their own: calcs.delete() keeps them in calc_trash (rows: {table: [columns, rows]})
# and calcs.restore() puts them back under the same ids (#426)
CALC_RECORDS = ("calc_runs", "calc_checks", "calc_failed")


def _calc_records_autoincrement(conn) -> None:
    """Once, on a file from before #426: calc_runs, calc_checks and calc_failed rebuilt with AUTOINCREMENT
    (_autoincrement, one transaction each), each sequence started past every id of the table stored anywhere: the
    table itself, the records of deleted calcs waiting in calc_trash, so no new record takes the id a restore will
    put back, and for calc_failed the spans named in judge-again audit rows. Nothing else holds these ids."""
    for t in CALC_RECORDS:
        held = [lambda c, t=t: _trashed_max(c, t), f"SELECT seq FROM sqlite_sequence WHERE name = '{t}'"]
        if t == "calc_failed":
            held.append(_judged_again_max)
        _autoincrement(conn, t, held)


def _ids_in(blob, read) -> int:
    """The largest id `read` finds in a JSON blob; 0 for a blob Python cannot read (logged): it cannot be restored
    either, so no id in it is waiting to come back."""
    try:
        return max((int(i) for i in read(json.loads(blob))), default=0)
    except (TypeError, ValueError, OverflowError, KeyError, IndexError, AttributeError) as exc:
        log.warning("db: a stored JSON blob could not be read (%s); its ids are not counted", exc)
        return 0


def _trashed_max(conn, table: str) -> int:
    """The largest `table` id kept in calc_trash (rows: {table: [columns, rows]}). Read by Python, not SQLite's
    json_each: Python's json.dumps wrote them, NaN and Infinity included, which SQLite before 3.42 refuses."""
    def ids(kept):
        cols, rows = kept.get(table) or (["id"], [])
        i = cols.index("id")
        return [r[i] for r in rows]
    return max((_ids_in(b, ids) for (b,) in conn.execute("SELECT rows FROM calc_trash WHERE rows IS NOT NULL")),
               default=0)


def _judged_again_max(conn) -> int:
    """The largest calc_failed id a judge-again audit row names (its detail's "span")."""
    return max((_ids_in(d, lambda x: [x["span"]] if x.get("span") is not None else []) for (d,) in conn.execute(
        "SELECT detail FROM calc_audit WHERE action = 'judge-again' AND detail IS NOT NULL")), default=0)


def _dirty_log_autoincrement(conn) -> None:
    """Once, on a file from before Dec 23: dirty_log rebuilt with AUTOINCREMENT, and its sequence started past every
    id a calc or staged version has read up to, so no later write gets an id they would pass over."""
    def plain():
        row = conn.sql.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'dirty_log'").fetchone()
        return row is not None and "AUTOINCREMENT" not in row[0].upper()

    if not plain():
        return
    with conn.transaction():
        if not plain():  # another process opening the same file did it first
            return
        cols = [r[1] for r in conn.sql.execute("PRAGMA table_info(dirty_log)")]
        conn.sql.execute("CREATE TABLE dirty_log_new (id INTEGER PRIMARY KEY AUTOINCREMENT, p INTEGER NOT NULL, "
                         "from_ms INTEGER NOT NULL, to_ms INTEGER, mask INTEGER NOT NULL DEFAULT 0)")
        keep = [c for c in cols if c in ("id", "p", "from_ms", "to_ms", "mask")]
        conn.sql.execute(f"INSERT INTO dirty_log_new ({', '.join(keep)}) SELECT {', '.join(keep)} FROM dirty_log")
        conn.sql.execute("DROP TABLE dirty_log")
        conn.sql.execute("ALTER TABLE dirty_log_new RENAME TO dirty_log")
        seq = conn.sql.execute(
            "SELECT max(coalesce((SELECT max(id) FROM dirty_log), 0), coalesce((SELECT max(dirty_seen) FROM calcs), 0), "
            "coalesce((SELECT max(dirty_seen) FROM calc_stage), 0))").fetchone()[0]
        conn.sql.execute("DELETE FROM sqlite_sequence WHERE name = 'dirty_log'")
        conn.sql.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('dirty_log', ?)", (seq,))


# meta values that are alarm ids (findings.sync reads alarms with id > findings_alarm_seen; findings_from_alarm is the
# id findings started from). A new alarm id at or below one of them would never be read. Every meta key the code
# writes is either here or in META_NOT_ALARM_IDS (tests/test_single_alarm_ids.py checks the code against both)
ALARM_ID_META = ("findings_alarm_seen", "findings_from_alarm")
META_NOT_ALARM_IDS = ("jwt_secret", "syslog_sent", "snapshot_links_from", "findings_rescan_judged", "findings_history_taken",
                      "energy_site_days",  # a time (#614: daily-energy calcs computed again once), not an alarm id
                      "findings_replays_taken",  # a time (#396: the stored replays read once), not an alarm id
                      "system_alarms_notify_from",  # a time (#416 upgrade watermark), not an alarm id
                      "points_gen",  # a count of point deletions and renames (#425), not an alarm id
                      "mixed_gen")  # a count of changes to mixed_points and recomputing (#414), not an alarm id


def _masked(sql: str, names: bool = False, keywords: bool = False) -> str:
    """`sql`, same length, with comments, string literals and quoted names holding anything but letters, digits and _
    blanked, and the quotes of a plain quoted name ("x", `x`, [x]) turned to spaces around it, so a search finds only
    real SQL and sees a quoted name as the name. `names`: every quoted name kept (to find objects by name).
    `keywords`: every quoted name blanked too (a keyword is never quoted: a quoted "autoincrement" is a name)."""
    def blank(m):
        t = m.group(0)
        if t[0] in "\"`[" and not keywords and (names or re.fullmatch(r"\w+", t[1:-1])):  # a plain quoted name reads as the name
            return " " + t[1:-1] + " "
        return " " * len(t)
    return re.sub(r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`(?:[^`]|``)*`|\[[^\]]*\]", blank, sql, flags=re.DOTALL)


def _alarms_id_decl(sql: str):
    """The `id INTEGER ...` column of a CREATE TABLE alarms, outside comments and text: (start, end of its
    constraints, the constraints as masked text), or None. Read at the table's own parenthesis depth, up to its comma."""
    m = _masked(sql)
    head = re.match(r"\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:main\s*\.\s*)?alarms\s*\(", m, re.IGNORECASE)
    if head is None:
        return None
    depth, i, start = 1, head.end(), head.end()
    while i < len(m) and depth:
        c = m[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if depth == 0 or (depth == 1 and c == ","):
            col = m[start:i]
            if re.match(r"\s*id\s+INTEGER\b", col, re.IGNORECASE):
                return start, i, col
            start = i + 1
        i += 1
    return None


def _alarms_state(sql: str) -> str:
    """"done" (id INTEGER PRIMARY KEY ... AUTOINCREMENT), "plain" (an id INTEGER PRIMARY KEY column to rebuild), or
    "other" (a form this upgrade does not rebuild: it says so instead of guessing)."""
    d = _alarms_id_decl(sql)
    kw = d and _masked(sql, keywords=True)[d[0]:d[1]]  # the id column's constraints, keywords only
    if d is None or not re.search(r"\bPRIMARY\s+KEY\b", kw, re.IGNORECASE) or re.search(r"\bKEY\s+DESC\b", kw, re.IGNORECASE):
        return "other"  # PRIMARY KEY DESC is not a rowid alias: AUTOINCREMENT is not allowed on it
    if re.search(r"\bAUTOINCREMENT\b", kw, re.IGNORECASE):
        return "done"
    return "other" if re.search(r"\)\s*(WITHOUT\s+ROWID\b)", _masked(sql), re.IGNORECASE) else "plain"


def _naming(conn, names: set[str]) -> list[tuple]:
    """Every view and trigger that names one of `names` or is on one of them, and (again) any that names or is on
    those views, in the order they were made: (rowid, name, type, sql)."""
    objs = conn.sql.execute("SELECT rowid, name, type, tbl_name, sql FROM sqlite_master "
                            "WHERE type IN ('view', 'trigger') AND sql IS NOT NULL ORDER BY rowid").fetchall()
    got: dict[str, tuple] = {}
    want = set(names)
    while True:
        more = False
        for rid, n, t, tbl, q in objs:
            if n in got:
                continue
            if tbl in want or any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", _masked(q, names=True), re.IGNORECASE)
                                  for w in want):
                got[n] = (rid, n, t, q)
                if t == "view":
                    want.add(n)
                more = True
        if not more:
            return sorted(got.values())


def _alarms_autoincrement(conn) -> None:
    """Once, on a file from before #418: alarms rebuilt with AUTOINCREMENT (every column, row, index and trigger kept;
    views and triggers anywhere that name it, or are on such a view, put back as they were), and its sequence
    started past every alarm id the file still holds: alarms.id, each column named alarm_id, and the meta
    watermarks (ALARM_ID_META), so no new alarm takes the id of a deleted one, with that one's notifications, mute
    or finding, or falls below what findings have already read."""
    def state():
        row = conn.sql.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'alarms'").fetchone()
        if row is None:
            return None, None
        st = _alarms_state(row[0])
        # and by what the file shows: an AUTOINCREMENT table that holds rows has its row in sqlite_sequence
        if st == "done" and conn.sql.execute("SELECT 1 FROM alarms LIMIT 1").fetchone() is not None and (
                conn.sql.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone() is None or
                conn.sql.execute("SELECT 1 FROM sqlite_sequence WHERE name = 'alarms'").fetchone() is None):
            raise RuntimeError("alarms: its table reads as AUTOINCREMENT but SQLite keeps no sequence for it (#418); "
                               "rebuild it by hand with id INTEGER PRIMARY KEY AUTOINCREMENT")
        return st, row[0]

    if state()[0] in (None, "done"):
        return
    with conn.transaction():
        st, sql = state()
        if st in (None, "done"):  # another process opening the same file did it first
            return
        if st == "other":
            raise RuntimeError("alarms: its table is not the `id INTEGER PRIMARY KEY` rowid form this upgrade rebuilds "
                               "(#418); rebuild it by hand with id INTEGER PRIMARY KEY AUTOINCREMENT")
        if conn.sql.execute("SELECT 1 FROM sqlite_master WHERE name = 'alarms_new'").fetchone():
            raise RuntimeError("alarms: a table named alarms_new is in the way of the #418 upgrade; rename it")
        _s, end, _col = _alarms_id_decl(sql)
        col = _masked(sql, keywords=True)[_s:end]
        pk = re.search(r"\bPRIMARY\s+KEY\b(?:\s+(?:ASC|DESC)\b)?(?:\s+ON\s+CONFLICT\s+\w+)?", col, re.IGNORECASE)
        at = _s + pk.end()
        new = sql[:at] + " AUTOINCREMENT" + sql[at:]
        paren = _masked(new).index("(")
        new = "CREATE TABLE alarms_new " + new[paren:]
        keep = _naming(conn, {"alarms"})
        for _r, n, t, _q in reversed(keep):
            conn.sql.execute(f'DROP {t.upper()} IF EXISTS "{n.replace(chr(34), chr(34) * 2)}"')
        indexes = [r[0] for r in conn.sql.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'alarms' AND sql IS NOT NULL")]
        cols = ", ".join(f'"{r[1]}"' for r in conn.sql.execute("PRAGMA table_info(alarms)"))
        stats = conn.sql.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone() is not None and \
            conn.sql.execute("SELECT 1 FROM sqlite_stat1 WHERE tbl = 'alarms'").fetchone() is not None
        conn.sql.execute(new)
        conn.sql.execute(f"INSERT INTO alarms_new ({cols}) SELECT {cols} FROM alarms")
        conn.sql.execute("DROP TABLE alarms")
        conn.sql.execute("ALTER TABLE alarms_new RENAME TO alarms")
        for ix in indexes:
            conn.sql.execute(ix)
        for _r, _n, _t, q in keep:
            conn.sql.execute(q)
        if stats:  # the planner's statistics for alarms went with the old table: gathered again
            conn.sql.execute("ANALYZE alarms")
        held = ["SELECT max(CASE WHEN typeof(id) = 'integer' THEN id END) FROM alarms"]
        for (t,) in conn.sql.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            if t != "alarms" and "alarm_id" in {r[1] for r in conn.sql.execute(f'PRAGMA table_info("{t}")')}:
                held.append(f"SELECT max(CASE WHEN typeof(alarm_id) = 'integer' THEN alarm_id END) FROM \"{t}\"")
        marks = ", ".join("?" * len(ALARM_ID_META))
        held.append(f"SELECT max(CAST(v AS INTEGER)) FROM meta WHERE k IN ({marks}) AND trim(v) GLOB '[0-9]*'")
        seq = 0
        for q in held:
            v = conn.sql.execute(q, ALARM_ID_META if "FROM meta" in q else ()).fetchone()[0]
            seq = max(seq, v or 0)
        conn.sql.execute("DELETE FROM sqlite_sequence WHERE name = 'alarms'")
        conn.sql.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('alarms', ?)", (seq,))
        if state()[0] != "done":  # checked on the table as stored, not on the text written
            raise RuntimeError("alarms: the #418 rebuild did not give id AUTOINCREMENT")


class Pool:
    """psycopg_pool's `connection()` shape over one SQLite file.

    A connection is lent for the outermost `with` and comes back after it;
    a nested `connection()` in the same thread gets the same one (inside a
    transaction it must: a second connection would wait on the first's
    write lock). At most MAX_IDLE are kept; the rest are closed on return.
    It used to keep one connection per thread for the thread's life, closed
    when the thread's locals were collected: a request thread per HTTP
    request, so on free-threaded CPython (later collection) the file
    handles ran out at 1,024 under load."""

    MAX_IDLE = 16

    def __init__(self, path: str | Path):
        self.path = str(path)
        self._local = threading.local()
        self._idle: list[Db] = []
        self._lock = threading.Lock()
        self.opened = 0  # connections ever opened (tests, stats)
        if self.path != ":memory:" and not self.path.startswith("file:"):
            # owner only: it holds the session-signing key, source passwords and Windrow command keys
            os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
            for f in (self.path, self.path + "-wal", self.path + "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    os.chmod(f, 0o600)
        with self.connection() as conn:
            tables = {r[0] for r in conn.sql.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            conn.sql.executescript(SCHEMA)
            if "findings" not in tables and "alarms" in tables:
                # findings arrive on a database that already has alarms (OP-1): the faults stored before are
                # history. findings.sync holds the ones still open, and once takes the recent cleared ones judged
                # on valid inputs, "found in history when findings started"; older ones stay history
                conn.sql.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('findings_from_alarm', "
                                 "(SELECT coalesce(max(id), 0) FROM alarms))")
            # #416: a system alarm (a connector, a process: notify.owed) always notifies, from the first start with
            # this change: one that cleared before it is history, never sent on upgrade; one still open is sent once
            conn.sql.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('system_alarms_notify_from', ?)",
                             (str(time.time()),))
            for table, column, decl in COLUMNS_ADDED:  # columns added after a table first shipped
                have = {r[1] for r in conn.sql.execute(f"PRAGMA table_info({table})")}
                if column not in have:
                    with conn.transaction():  # the column and what comes with it, or neither
                        if column in {r[1] for r in conn.sql.execute(f"PRAGMA table_info({table})")}:
                            continue  # another process opening the same file added it first
                        conn.sql.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                        if (table, column) == ("finding_occurrences", "counted"):
                            conn.sql.execute(COUNTED_FILL)
                        if (table, column) == ("users", "code"):
                            _grant_code_to_existing_admins(conn.sql)
                        if (table, column) == ("finding_snapshots", "event_id"):
                            conn.sql.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('snapshot_links_from', "
                                             "(SELECT coalesce(max(id), 0) FROM finding_snapshots))")
            # #396: the pack rule of each finding raised by a rule pack's rule before findings kept it (or by a
            # release before it, after a downgrade): what a finding of a rule deleted and switched on again is found
            # by. Only where it is not set; one statement, so safe to run again
            conn.sql.execute("UPDATE findings SET pack_rule = (SELECT r.pack_rule FROM rules r WHERE r.id = "
                             "findings.rule_id) WHERE pack_rule IS NULL AND kind != 'manual' AND EXISTS (SELECT 1 "
                             "FROM rules r WHERE r.id = findings.rule_id AND r.pack_rule IS NOT NULL)")
            # the tables rebuilt with AUTOINCREMENT, once every table has every column (COLUMNS_ADDED, above): a
            # rebuild's rename has SQLite check every trigger and view again, and one in SCHEMA may read a column
            # only COLUMNS_ADDED gives an older file (findings_rule reads findings.pack_rule, #460)
            _points_autoincrement(conn)
            _dirty_log_autoincrement(conn)
            _alarms_autoincrement(conn)
            _calc_records_autoincrement(conn)
            conn.sql.execute(RULES_CODE_EDITED)
            conn.sql.execute(RULES_VERDICT_CHANGED)
            conn.sql.execute(ALARMS_UNDECIDED)


    @contextmanager
    def connection(self):
        held = getattr(self._local, "held", None)
        if held is not None:  # nested: the connection this thread already has
            yield held
            return
        with self._lock:
            db = self._idle.pop() if self._idle else None
        if db is None:
            db = Db(self.path)
            self.opened += 1
        self._local.held = db
        try:
            yield db
        except BaseException:
            db._point_ids.clear()  # what it made may have been rolled back, by SQLite itself if not by us (#425)
            raise
        finally:
            self._local.held = None
            if db.sql.in_transaction:  # an exception inside an open transaction: don't lend it on
                db.sql.rollback()
                db._point_ids.clear()
            with self._lock:
                keep = len(self._idle) < self.MAX_IDLE
                if keep:
                    self._idle.append(db)
            if not keep:
                db.sql.close()

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for db in idle:
            db.sql.close()
