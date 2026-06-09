"""
SQLite layer for InstaBot.

Design rules (mirror the Threads bot):
- WAL mode is set on every _connect() so multi-process readers/writers don't
  deadlock under coordinator + N workers.
- Every public function uses `with closing(_connect()) as conn:` so file
  handles are released even when an exception is raised mid-query.
- update_account whitelists allowed columns (_UPDATABLE_COLUMNS) so a typo'd
  kwarg raises instead of silently no-op'ing, and so user input can never
  forge column names.
- ALTER TABLE migrations are wrapped in try/except OperationalError — running
  init_db on an existing DB is idempotent.

Instagram-specific additions over the Threads schema:
- cooldown_until + state='cooldown' for action-block recovery
- sleep_start_hour + sleep_duration_hours (deterministic from hash(username))
- target_posts: per-account list of post URLs to scrape commenters from
- scraped_users: usernames harvested from target post comments
- get_daily_counts() returns all five capped action types (follows, unfollows,
  likes, comments, posts), not just posts/comments
"""
from __future__ import annotations

import csv
import io
import os
import random
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

DB_PATH = os.path.join(os.path.dirname(__file__), "bot.db")


# Daily caps — Instagram is stricter than Threads. These are entry requirements,
# not knobs. Workers query get_daily_counts() against actions_log before every
# action and skip when capped. Hard-coded here so a settings preset can't lower
# them "for testing" — see the brief's non-negotiable safety constraints.
DAILY_CAPS = {
    "follow":   50,
    "unfollow": 50,
    "like":     60,
    "comment":  20,
    "post":      5,
    # DMs are the single fastest way to get flagged. Default 15/day is
    # well below the "casual heavy user" threshold; a fresh account
    # should run lower still (manually edit this for the first weeks).
    "dm":       15,
}

# Min seconds between any two actions on the same account (cap-allowed or not).
INTER_ACTION_MIN_SECONDS = 3

# Default cooldown after action-block detection.
ACTION_BLOCK_COOLDOWN_HOURS = 4


def _connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
    except sqlite3.OperationalError:
        pass
    return conn


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

# init_db is idempotent and called from every tab's refresh tick + every
# worker spawn. Running the full CREATE TABLE / ALTER TABLE / CREATE INDEX
# script on every call is expensive on a DB with many rows (the failed
# ALTERs alone open a write transaction). Cache a "schema settled" flag
# at module level so post-startup calls are a near-free no-op.
#
# This is process-local: each child worker process re-runs the schema once
# on its first call, which is correct (Python multiprocessing fork/spawn
# starts a fresh module state). The cache is bypassed by force=True
# when the caller has a reason to re-attempt the migrations.
_SCHEMA_INITIALIZED = False


def init_db(force: bool = False):
    global _SCHEMA_INITIALIZED
    if _SCHEMA_INITIALIZED and not force:
        return
    with closing(_connect()) as conn:
        c = conn.cursor()
        c.executescript("""
            CREATE TABLE IF NOT EXISTS accounts (
                username             TEXT PRIMARY KEY,
                adspower_id          TEXT NOT NULL,
                state                TEXT DEFAULT 'pending',
                setup_done           INTEGER DEFAULT 0,
                warmup_done          INTEGER DEFAULT 0,
                warmup_start         TEXT,
                last_post_time       TEXT,
                last_comment_time    TEXT,
                last_follow_time     TEXT,
                last_unfollow_time   TEXT,
                last_like_time       TEXT,
                last_action_time     TEXT,
                cooldown_until       TEXT,
                sleep_start_hour     INTEGER,
                sleep_duration_hours INTEGER,
                media_folder         TEXT DEFAULT '',
                follow_list          TEXT DEFAULT '',
                retry_count          INTEGER DEFAULT 0,
                created_at           TEXT DEFAULT (datetime('now')),
                updated_at           TEXT DEFAULT (datetime('now')),
                notes                TEXT
            );

            CREATE TABLE IF NOT EXISTS follow_lists (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                name    TEXT NOT NULL UNIQUE,
                handles TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS actions_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                username    TEXT NOT NULL,
                action      TEXT NOT NULL,
                status      TEXT NOT NULL,
                details     TEXT,
                ts          TEXT DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_actions_log_user_ts
                ON actions_log(username, ts);
            CREATE INDEX IF NOT EXISTS idx_actions_log_user_action_ts
                ON actions_log(username, action, ts);

            CREATE TABLE IF NOT EXISTS follow_queue (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                username    TEXT NOT NULL,
                target      TEXT NOT NULL,
                followed_at TEXT,
                unfollow_at TEXT,
                unfollowed  INTEGER DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_follow_queue_user_due
                ON follow_queue(username, unfollowed, unfollow_at);

            -- Per-account list of Instagram post URLs to scrape commenters from.
            CREATE TABLE IF NOT EXISTS target_posts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                username        TEXT NOT NULL,
                post_url        TEXT NOT NULL,
                last_scraped_at TEXT,
                scrape_count    INTEGER DEFAULT 0,
                added_at        TEXT DEFAULT (datetime('now')),
                UNIQUE(username, post_url)
            );

            -- Per-account list of Instagram profile URLs whose FOLLOWERS we
            -- scrape into scraped_users. Same shape as target_posts but
            -- targets a different IG surface (followers modal vs comments).
            CREATE TABLE IF NOT EXISTS target_profiles (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                username        TEXT NOT NULL,
                profile_url     TEXT NOT NULL,
                last_scraped_at TEXT,
                scrape_count    INTEGER DEFAULT 0,
                added_at        TEXT DEFAULT (datetime('now')),
                UNIQUE(username, profile_url)
            );

            -- Usernames harvested from target_posts comment sections OR
            -- from target_profiles follower lists (target_post_url stores
            -- a profile URL in the latter case — same column reused).
            -- mass_follow_status: 'pending' | 'followed' | 'skipped' | 'failed'
            -- dm_status:          'pending' | 'sent'     | 'skipped' | 'failed'
            CREATE TABLE IF NOT EXISTS scraped_users (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                source_username     TEXT NOT NULL,
                target_post_url     TEXT NOT NULL,
                scraped_username    TEXT NOT NULL,
                scraped_display_name TEXT,
                scraped_at          TEXT DEFAULT (datetime('now')),
                mass_follow_status  TEXT DEFAULT 'pending',
                dm_status           TEXT DEFAULT 'pending',
                dm_sent_at          TEXT,
                UNIQUE(source_username, scraped_username)
            );

            CREATE INDEX IF NOT EXISTS idx_scraped_users_status
                ON scraped_users(source_username, mass_follow_status);
            -- idx_scraped_users_dm_status is created AFTER the dm_status
            -- migration below — putting it here would fail on legacy DBs
            -- that don't have dm_status yet.
        """)
        conn.commit()

        # ── Migrations: add columns to accounts that may not exist on older DBs.
        # Each ALTER is its own try/except so a partial migration doesn't abort
        # the rest. Order doesn't matter — they all default to safe values.
        for col, definition in [
            ("last_like_time",        "TEXT"),
            ("last_action_time",      "TEXT"),
            ("cooldown_until",        "TEXT"),
            ("sleep_start_hour",      "INTEGER"),
            ("sleep_duration_hours",  "INTEGER"),
            ("media_folder",          "TEXT DEFAULT ''"),
            ("follow_list",           "TEXT DEFAULT ''"),
            ("retry_count",           "INTEGER DEFAULT 0"),
        ]:
            try:
                c.execute(f"ALTER TABLE accounts ADD COLUMN {col} {definition}")
                conn.commit()
            except sqlite3.OperationalError:
                pass

        # Same pattern for scraped_users — DM fields are added by migration
        # so existing DBs from earlier runs pick them up.
        for col, definition in [
            ("dm_status",      "TEXT DEFAULT 'pending'"),
            ("dm_sent_at",     "TEXT"),
        ]:
            try:
                c.execute(f"ALTER TABLE scraped_users ADD COLUMN {col} {definition}")
                conn.commit()
            except sqlite3.OperationalError:
                pass

        # Now that dm_status definitely exists, create its index. Wrapped
        # in try/except so a partial migration doesn't poison init_db.
        try:
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_scraped_users_dm_status "
                "ON scraped_users(source_username, dm_status)"
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass

    _SCHEMA_INITIALIZED = True


# Whitelist of columns settable via update_account. Guards against typo'd
# kwargs silently no-op'ing AND blocks SQL injection through caller-supplied
# column names. Add new columns here when extending the schema.
_UPDATABLE_COLUMNS = frozenset({
    "adspower_id", "state", "setup_done", "warmup_done", "warmup_start",
    "last_post_time", "last_comment_time", "last_follow_time",
    "last_unfollow_time", "last_like_time", "last_action_time",
    "cooldown_until", "sleep_start_hour", "sleep_duration_hours",
    "media_folder", "follow_list", "retry_count", "updated_at", "notes",
})


# ─────────────────────────────────────────────────────────────────────────────
# Account loading + lifecycle queries
# ─────────────────────────────────────────────────────────────────────────────

def load_accounts_from_file(filepath):
    """Read accounts.txt and upsert accounts.

    CSV format per line (paths may contain commas if quoted):
        username,adspower_id
        username,adspower_id,media_folder
        username,adspower_id,media_folder,follow_list_name

    Sleep windows are assigned deterministically from hash(username) on first
    load, so account A is always asleep 02:00-09:00 UTC and account B is
    always asleep 14:00-22:00 UTC. Stable across restarts; no two accounts
    coincidentally pile into the same window.
    """
    if not os.path.exists(filepath):
        return

    with open(filepath, "r", encoding="utf-8") as f:
        cleaned = io.StringIO()
        for line in f:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                cleaned.write(line)
        cleaned.seek(0)
        rows = list(csv.reader(cleaned))

    with closing(_connect()) as conn:
        c = conn.cursor()
        # Strip stray "@" prefix records from older rows (defensive — same as
        # the Threads bot's load fix).
        c.execute("DELETE FROM accounts WHERE username LIKE '@%'")
        conn.commit()

        for parts in rows:
            parts = [p.strip() for p in parts]
            if len(parts) < 2:
                continue
            username    = parts[0].lstrip("@")
            adspower_id = parts[1]
            media_folder = parts[2] if len(parts) > 2 else ""
            follow_list  = parts[3] if len(parts) > 3 else ""

            sleep_start, sleep_dur = _derive_sleep_window(username)

            c.execute(
                """
                INSERT INTO accounts
                    (username, adspower_id, media_folder, follow_list,
                     sleep_start_hour, sleep_duration_hours)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    adspower_id = excluded.adspower_id,
                    media_folder = CASE WHEN excluded.media_folder!=''
                                        THEN excluded.media_folder
                                        ELSE media_folder END,
                    follow_list  = CASE WHEN excluded.follow_list!=''
                                        THEN excluded.follow_list
                                        ELSE follow_list  END,
                    sleep_start_hour     = COALESCE(sleep_start_hour,     excluded.sleep_start_hour),
                    sleep_duration_hours = COALESCE(sleep_duration_hours, excluded.sleep_duration_hours)
                """,
                (username, adspower_id, media_folder, follow_list,
                 sleep_start, sleep_dur),
            )
        conn.commit()


def _derive_sleep_window(username: str):
    """Deterministic 6-9h sleep window from hash(username).

    Uses a private Random(seed) instance so we don't pollute the global
    random state. Same username → same window across runs.
    """
    rng = random.Random(hash(f"sleep:{username}"))
    return rng.randint(0, 23), rng.randint(6, 9)


def _is_row_in_sleep_window(row: dict) -> bool:
    """is_in_sleep_window logic, but reads directly from a row dict so we
    don't re-hit the DB for every candidate during get_pending_accounts."""
    start = row.get("sleep_start_hour")
    dur = row.get("sleep_duration_hours")
    if start is None or dur is None:
        return False
    now_hour = datetime.utcnow().hour
    end = (start + dur) % 24
    if start < end:
        return start <= now_hour < end
    return now_hour >= start or now_hour < end


def get_pending_accounts(limit, exclude_sleeping: bool = True):
    """Return accounts the coordinator should consider running.

    Resume order: active → warmup → setup → pending → error → cooldown.
    Skips accounts whose cooldown_until > now.
    Skips needs_verification and invalid entirely.

    By default (exclude_sleeping=True) also skips accounts currently inside
    their sleep window. The coordinator wants this filtering: spawning a
    worker that immediately exits because of the sleep window creates a
    respawn loop that burns CPU and floods the log. UI / status queries
    pass exclude_sleeping=False to see the full eligible set.

    We over-fetch (LIMIT limit*5) then filter sleeping rows in Python rather
    than encoding the wrap-around sleep check in SQL — the row count is
    small (15-40 active accounts) and Python keeps the logic in one place
    (matches is_in_sleep_window). For 1000+ accounts, switch to a SQL CASE
    over strftime('%H','now').
    """
    now = datetime.utcnow().isoformat()
    over_fetch = limit * 5 if exclude_sleeping else limit
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT * FROM accounts
            WHERE state IN ('pending','setup','warmup','error','active','cooldown')
              AND (cooldown_until IS NULL OR cooldown_until <= ?)
            ORDER BY
                CASE state
                    WHEN 'active'   THEN 0
                    WHEN 'warmup'   THEN 1
                    WHEN 'setup'    THEN 2
                    WHEN 'pending'  THEN 3
                    WHEN 'error'    THEN 4
                    WHEN 'cooldown' THEN 5
                    ELSE 6
                END,
                created_at
            LIMIT ?
            """,
            (now, over_fetch),
        ).fetchall()

    results = [dict(r) for r in rows]
    if exclude_sleeping:
        results = [r for r in results if not _is_row_in_sleep_window(r)]
    return results[:limit]


def count_sleeping_accounts(subset: list | None = None) -> int:
    """How many non-terminal accounts are currently in their sleep window.
    Used by the coordinator to decide whether to keep polling after slots
    empty (don't quit just because every account is asleep).

    When `subset` is provided (a list of usernames), the count is restricted
    to those accounts — useful when multiple coordinators each manage a
    disjoint subset and need their own "any of mine still sleeping?" check.
    """
    sql = """
        SELECT username, sleep_start_hour, sleep_duration_hours FROM accounts
        WHERE state IN ('pending','setup','warmup','error','active','cooldown')
          AND sleep_start_hour IS NOT NULL
          AND sleep_duration_hours IS NOT NULL
    """
    params: list = []
    if subset:
        placeholders = ",".join("?" * len(subset))
        sql += f" AND username IN ({placeholders})"
        params.extend(subset)
    with closing(_connect()) as conn:
        rows = conn.execute(sql, params).fetchall()
    return sum(1 for r in rows if _is_row_in_sleep_window(dict(r)))


def has_runnable_accounts(subset: list | None = None) -> bool:
    """True if there's at least one non-terminal account in the DB, regardless
    of whether it's currently sleeping or in cooldown. Used by the coordinator's
    main loop so it doesn't exit while accounts are temporarily idle.

    When `subset` is provided, only those usernames count toward the check
    — so a coordinator with subset=['PROF1','PROF3'] doesn't keep itself
    alive just because PROF2 (managed by a different coordinator) still has
    runnable state.
    """
    sql = """
        SELECT 1 FROM accounts
        WHERE state IN ('pending','setup','warmup','error','active','cooldown')
    """
    params: list = []
    if subset:
        placeholders = ",".join("?" * len(subset))
        sql += f" AND username IN ({placeholders})"
        params.extend(subset)
    sql += " LIMIT 1"
    with closing(_connect()) as conn:
        row = conn.execute(sql, params).fetchone()
    return row is not None


def get_all_accounts():
    """Used by the GUI to populate the Accounts tab and dashboard widgets."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM accounts ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def reset_running_accounts():
    """Recover from a previous crash: anything stuck at 'running' goes back to 'error'."""
    with closing(_connect()) as conn:
        conn.execute(
            "UPDATE accounts SET state='error', notes='reset from stuck running state' "
            "WHERE state='running'"
        )
        conn.commit()


def get_account(username):
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE username=?", (username,)
        ).fetchone()
    return dict(row) if row else None


def update_account(username, **kwargs):
    if not kwargs:
        return
    bad = [k for k in kwargs if k not in _UPDATABLE_COLUMNS]
    if bad:
        raise ValueError(f"update_account: unknown column(s) {bad}")
    kwargs["updated_at"] = datetime.utcnow().isoformat()
    fields = ", ".join(f"{k} = ?" for k in kwargs)
    values = list(kwargs.values()) + [username]
    with closing(_connect()) as conn:
        conn.execute(f"UPDATE accounts SET {fields} WHERE username=?", values)
        conn.commit()


def remove_account(username):
    """Delete an account and all its dependent rows (follow_queue, target_posts,
    scraped_users, actions_log). Used by the Accounts tab × button."""
    with closing(_connect()) as conn:
        c = conn.cursor()
        c.execute("DELETE FROM accounts        WHERE username=?", (username,))
        c.execute("DELETE FROM follow_queue    WHERE username=?", (username,))
        c.execute("DELETE FROM target_posts    WHERE username=?", (username,))
        c.execute("DELETE FROM scraped_users   WHERE source_username=?", (username,))
        c.execute("DELETE FROM actions_log     WHERE username=?", (username,))
        conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Action log + daily caps
# ─────────────────────────────────────────────────────────────────────────────

def log_action(username, action, status, details=""):
    """Record an action attempt. Workers also call update_account to bump
    last_action_time so the inter-action 3s delay can be enforced."""
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO actions_log (username, action, status, details) "
            "VALUES (?, ?, ?, ?)",
            (username, action, status, details),
        )
        conn.commit()


def get_daily_counts(username):
    """Returns the count of each capped action type performed today (UTC).

    Counts only status='ok' rows so failed attempts don't burn the cap. Lives
    next to DAILY_CAPS so callers can `if counts[a] >= DAILY_CAPS[a]: skip`.

    Action names returned: follow, unfollow, like, comment, post. The 'post'
    bucket combines 'image_post' and any future post types.
    """
    today = datetime.utcnow().strftime("%Y-%m-%d")
    counts = {k: 0 for k in DAILY_CAPS}
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT action, COUNT(*) AS n
            FROM actions_log
            WHERE username=? AND status='ok' AND ts LIKE ?
            GROUP BY action
            """,
            (username, f"{today}%"),
        ).fetchall()

    for r in rows:
        action = r["action"]
        n = r["n"]
        # Map raw action names to cap buckets. 'image_post', 'carousel_post',
        # 'text_post' all count toward the 'post' cap.
        if action in ("image_post", "carousel_post", "text_post", "post"):
            counts["post"] += n
        elif action in ("follow", "mass_follow"):
            counts["follow"] += n
        elif action in ("unfollow", "mass_unfollow"):
            counts["unfollow"] += n
        elif action in ("like",):
            counts["like"] += n
        elif action in ("comment", "outreach_comment"):
            counts["comment"] += n
        elif action in ("dm", "mass_dm"):
            counts["dm"] += n
    return counts


def get_daily_counts_aggregate():
    """Sum of every cap bucket across ALL accounts for today (UTC).

    Single GROUP BY query — used by the Dashboard tile so it doesn't have
    to run N separate get_daily_counts calls (which used to be a per-tick
    N+1 hot spot blocking the UI thread)."""
    today = datetime.utcnow().strftime("%Y-%m-%d")
    counts = {k: 0 for k in DAILY_CAPS}
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT action, COUNT(*) AS n
            FROM actions_log
            WHERE status='ok' AND ts LIKE ?
            GROUP BY action
            """,
            (f"{today}%",),
        ).fetchall()
    for r in rows:
        action = r["action"]
        n = r["n"]
        if action in ("image_post", "carousel_post", "text_post", "post"):
            counts["post"] += n
        elif action in ("follow", "mass_follow"):
            counts["follow"] += n
        elif action in ("unfollow", "mass_unfollow"):
            counts["unfollow"] += n
        elif action in ("like",):
            counts["like"] += n
        elif action in ("comment", "outreach_comment"):
            counts["comment"] += n
        elif action in ("dm", "mass_dm"):
            counts["dm"] += n
    return counts


def cap_remaining(username):
    """How many of each action are still allowed today. Used by the dashboard
    and by tasks before deciding to attempt an action."""
    counts = get_daily_counts(username)
    return {k: max(0, DAILY_CAPS[k] - counts.get(k, 0)) for k in DAILY_CAPS}


def can_perform(username, action_type):
    """True if the account is under the daily cap AND past the inter-action
    minimum gap. Returns False if either guard trips. Treats unknown action
    types as uncapped (returns True) — only the five explicit buckets count.

    Note: this checks the cap and the 3s gap. It does NOT check sleep windows
    or cooldown — those are enforced one level up in worker.py because they
    are coarser than per-action gating.
    """
    if action_type in DAILY_CAPS:
        counts = get_daily_counts(username)
        if counts[action_type] >= DAILY_CAPS[action_type]:
            return False

    acct = get_account(username)
    if acct and acct.get("last_action_time"):
        try:
            last = datetime.fromisoformat(acct["last_action_time"])
            if (datetime.utcnow() - last).total_seconds() < INTER_ACTION_MIN_SECONDS:
                return False
        except (ValueError, TypeError):
            pass
    return True


def mark_action_time(username):
    """Bump last_action_time. Call after every action — failed or successful —
    so a rapid-fire failure loop still respects the inter-action gap."""
    update_account(username, last_action_time=datetime.utcnow().isoformat())


# ─────────────────────────────────────────────────────────────────────────────
# Sleep windows + cooldowns
# ─────────────────────────────────────────────────────────────────────────────

def is_in_sleep_window(username):
    """True if the current UTC hour falls inside the account's daily sleep window.

    Window can wrap midnight (e.g. start=22, dur=8 → asleep 22:00-06:00). Both
    sleep_start_hour and sleep_duration_hours are assigned by load_accounts_from_file
    and remain stable for the account's lifetime.
    """
    acct = get_account(username)
    if not acct:
        return False
    start = acct.get("sleep_start_hour")
    dur   = acct.get("sleep_duration_hours")
    if start is None or dur is None:
        return False
    now_hour = datetime.utcnow().hour
    end = (start + dur) % 24
    if start < end:
        return start <= now_hour < end
    return now_hour >= start or now_hour < end


def set_cooldown(username, hours=ACTION_BLOCK_COOLDOWN_HOURS, reason=""):
    """Flip account to 'cooldown' state for N hours. Called by checkpoint
    detection when an action-block modal is encountered."""
    until = (datetime.utcnow() + timedelta(hours=hours)).isoformat()
    update_account(username, state="cooldown", cooldown_until=until,
                   notes=f"cooldown {hours}h: {reason}"[:500])
    log_action(username, "cooldown", "set", f"{hours}h — {reason}")


def is_in_cooldown(username):
    acct = get_account(username)
    if not acct or not acct.get("cooldown_until"):
        return False
    try:
        return datetime.fromisoformat(acct["cooldown_until"]) > datetime.utcnow()
    except (ValueError, TypeError):
        return False


def clear_cooldown_if_expired(username):
    """Called at worker entry: if cooldown_until has passed, flip state back
    to active so the worker proceeds."""
    acct = get_account(username)
    if not acct or acct.get("state") != "cooldown":
        return False
    until = acct.get("cooldown_until")
    if not until:
        update_account(username, state="active")
        return True
    try:
        if datetime.fromisoformat(until) <= datetime.utcnow():
            update_account(username, state="active", cooldown_until=None,
                           notes="cooldown expired")
            return True
    except (ValueError, TypeError):
        pass
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Follow queue (scheduled unfollows)
# ─────────────────────────────────────────────────────────────────────────────

def add_to_follow_queue(username, targets, unfollow_after_seconds):
    now = datetime.utcnow()
    unfollow_at = (now + timedelta(seconds=unfollow_after_seconds)).isoformat()
    with closing(_connect()) as conn:
        for target in targets:
            conn.execute(
                "INSERT INTO follow_queue (username, target, followed_at, unfollow_at) "
                "VALUES (?, ?, ?, ?)",
                (username, target, now.isoformat(), unfollow_at),
            )
        conn.commit()


def get_due_unfollows(username, limit=50):
    now = datetime.utcnow().isoformat()
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM follow_queue "
            "WHERE username=? AND unfollowed=0 AND unfollow_at<=? "
            "ORDER BY unfollow_at LIMIT ?",
            (username, now, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_unfollowed(follow_id):
    with closing(_connect()) as conn:
        conn.execute(
            "UPDATE follow_queue SET unfollowed=1 WHERE id=?", (follow_id,)
        )
        conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Follow lists (named handle collections)
# ─────────────────────────────────────────────────────────────────────────────

def save_follow_list(name: str, handles: list):
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO follow_lists (name, handles) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET handles=excluded.handles",
            (name, "\n".join(h.strip().lstrip("@") for h in handles if h.strip())),
        )
        conn.commit()


def get_follow_list(name: str) -> list:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT handles FROM follow_lists WHERE name=?", (name,)
        ).fetchone()
    if not row or not row["handles"]:
        return []
    return [h for h in row["handles"].splitlines() if h.strip()]


def list_follow_lists() -> list:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT name FROM follow_lists ORDER BY name"
        ).fetchall()
    return [r["name"] for r in rows]


def delete_follow_list(name: str):
    with closing(_connect()) as conn:
        conn.execute("DELETE FROM follow_lists WHERE name=?", (name,))
        conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Target posts (per-account list of post URLs to scrape)
# ─────────────────────────────────────────────────────────────────────────────

def add_target_posts(username: str, post_urls: list) -> int:
    """Add post URLs to scrape commenters from. Returns count actually inserted
    (duplicates are silently skipped via the UNIQUE constraint)."""
    inserted = 0
    with closing(_connect()) as conn:
        for url in post_urls:
            url = url.strip()
            if not url:
                continue
            try:
                conn.execute(
                    "INSERT INTO target_posts (username, post_url) VALUES (?, ?)",
                    (username, url),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                pass  # already in list
        conn.commit()
    return inserted


def get_target_posts(username: str) -> list:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM target_posts WHERE username=? ORDER BY added_at DESC",
            (username,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_least_recently_scraped_target(username: str):
    """Used by the scraper task to pick which target to visit next.
    Order: never-scraped first, then oldest last_scraped_at."""
    with closing(_connect()) as conn:
        row = conn.execute(
            """
            SELECT * FROM target_posts
            WHERE username=?
            ORDER BY last_scraped_at IS NULL DESC, last_scraped_at ASC
            LIMIT 1
            """,
            (username,),
        ).fetchone()
    return dict(row) if row else None


def mark_target_scraped(target_id: int):
    now = datetime.utcnow().isoformat()
    with closing(_connect()) as conn:
        conn.execute(
            "UPDATE target_posts SET last_scraped_at=?, scrape_count=scrape_count+1 "
            "WHERE id=?",
            (now, target_id),
        )
        conn.commit()


def delete_target_post(target_id: int):
    with closing(_connect()) as conn:
        conn.execute("DELETE FROM target_posts WHERE id=?", (target_id,))
        conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Target profiles (per-account list of profile URLs to scrape followers from)
# ─────────────────────────────────────────────────────────────────────────────

def add_target_profiles(username: str, profile_urls: list) -> int:
    """Add profile URLs (or @handles) to scrape followers from. Returns
    count actually inserted — duplicates are silently skipped via the
    UNIQUE(username, profile_url) constraint."""
    inserted = 0
    with closing(_connect()) as conn:
        for url in profile_urls:
            url = (url or "").strip()
            if not url:
                continue
            # Normalize: handle "@user", "user", or full URL → URL
            if url.startswith("@"):
                url = f"https://www.instagram.com/{url.lstrip('@')}/"
            elif not url.startswith("http"):
                url = f"https://www.instagram.com/{url.strip('/')}/"
            try:
                conn.execute(
                    "INSERT INTO target_profiles (username, profile_url) VALUES (?, ?)",
                    (username, url),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                pass
        conn.commit()
    return inserted


def get_target_profiles(username: str) -> list:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM target_profiles WHERE username=? ORDER BY added_at DESC",
            (username,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_least_recently_scraped_profile(username: str):
    """Used by the follower-scrape task to pick which profile to scrape next.
    Order: never-scraped first, then oldest last_scraped_at."""
    with closing(_connect()) as conn:
        row = conn.execute(
            """
            SELECT * FROM target_profiles
            WHERE username=?
            ORDER BY last_scraped_at IS NULL DESC, last_scraped_at ASC
            LIMIT 1
            """,
            (username,),
        ).fetchone()
    return dict(row) if row else None


def mark_profile_scraped(profile_id: int):
    now = datetime.utcnow().isoformat()
    with closing(_connect()) as conn:
        conn.execute(
            "UPDATE target_profiles SET last_scraped_at=?, scrape_count=scrape_count+1 "
            "WHERE id=?",
            (now, profile_id),
        )
        conn.commit()


def delete_target_profile(profile_id: int):
    with closing(_connect()) as conn:
        conn.execute("DELETE FROM target_profiles WHERE id=?", (profile_id,))
        conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# DM tracking helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_dm_candidates(source_username: str, limit: int = 50) -> list:
    """Return scraped_users rows that are eligible to receive a DM:
    followed via mass-follow but not yet DM'd. This is the candidate
    pool for the Run Mass DM button — the campaign sends to people we
    already follow (warmer signal than DMing strangers, slightly lower
    spam-flag risk)."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT * FROM scraped_users
            WHERE source_username = ?
              AND mass_follow_status = 'followed'
              AND (dm_status IS NULL OR dm_status = 'pending')
            ORDER BY scraped_at ASC
            LIMIT ?
            """,
            (source_username, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_dm_sent(scraped_id: int, status: str = "sent"):
    """Update dm_status + stamp dm_sent_at. status: 'sent'|'failed'|'skipped'."""
    now = datetime.utcnow().isoformat()
    with closing(_connect()) as conn:
        conn.execute(
            "UPDATE scraped_users SET dm_status=?, dm_sent_at=? WHERE id=?",
            (status, now, scraped_id),
        )
        conn.commit()


def count_dm_status(source_username: str) -> dict:
    """Group counts by dm_status for the Dashboard / DM tab.
    Restricted to rows that are 'followed' — only those are candidates."""
    sql = """
        SELECT COALESCE(dm_status, 'pending') AS s, COUNT(*) AS n
        FROM scraped_users
        WHERE source_username = ? AND mass_follow_status = 'followed'
        GROUP BY COALESCE(dm_status, 'pending')
    """
    out = {"pending": 0, "sent": 0, "skipped": 0, "failed": 0}
    with closing(_connect()) as conn:
        rows = conn.execute(sql, (source_username,)).fetchall()
    for r in rows:
        out[r["s"]] = r["n"]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Scraped users (commenters harvested from target_posts)
# ─────────────────────────────────────────────────────────────────────────────

def add_scraped_users(source_username: str, target_post_url: str,
                      users: list) -> int:
    """Insert scraped commenters. `users` is a list of (username, display_name)
    tuples. Duplicates per (source_username, scraped_username) are skipped.
    Returns number of NEW rows."""
    inserted = 0
    with closing(_connect()) as conn:
        for u in users:
            if isinstance(u, tuple):
                scraped_username, display_name = u
            else:
                scraped_username, display_name = u, ""
            scraped_username = (scraped_username or "").strip().lstrip("@")
            if not scraped_username:
                continue
            try:
                conn.execute(
                    """
                    INSERT INTO scraped_users
                        (source_username, target_post_url, scraped_username, scraped_display_name)
                    VALUES (?, ?, ?, ?)
                    """,
                    (source_username, target_post_url, scraped_username,
                     display_name or ""),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                pass
        conn.commit()
    return inserted


def sync_shared_scraped_pool(account: str) -> int:
    """Make the global scraped pool available to `account`.

    Scraped users are stored per-scraping-account (scraped_users.source_username),
    so by default each bot only sees the people IT scraped. This copies every
    *approved* scraped identity (anyone marked 'pending' or 'followed' by ANY
    account — i.e. they passed the identity filter somewhere) into `account`'s
    own rows as 'pending', skipping ones it already has.

    Why copy rows instead of querying globally: mass-follow / DM / the UI all
    key off (source_username, scraped_username) and track follow + DM status
    per account. Materializing per-account rows keeps all that code unchanged
    while letting every account draw from the combined pool. The UNIQUE
    constraint + INSERT OR IGNORE make this idempotent.

    'skipped' identities (filtered out as non-target) are NOT propagated, so a
    user the filter rejected for one account stays rejected everywhere.

    Returns the number of new rows added for `account`.
    """
    with closing(_connect()) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO scraped_users
                (source_username, target_post_url, scraped_username,
                 scraped_display_name, mass_follow_status)
            SELECT ?, 'shared',
                   s.scraped_username,
                   MAX(s.scraped_display_name),
                   'pending'
            FROM scraped_users s
            WHERE s.mass_follow_status IN ('pending', 'followed')
              AND NOT EXISTS (
                  SELECT 1 FROM scraped_users x
                  WHERE x.source_username = ?
                    AND x.scraped_username = s.scraped_username
              )
            GROUP BY s.scraped_username
            """,
            (account, account),
        )
        conn.commit()
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def get_scraped_users(source_username: str = None, status: str = None,
                     limit: int = None) -> list:
    """Filter by source account and/or mass_follow_status. status='pending' is
    the typical query for the mass-follow runner."""
    sql = "SELECT * FROM scraped_users WHERE 1=1"
    params = []
    if source_username:
        sql += " AND source_username=?"
        params.append(source_username)
    if status:
        sql += " AND mass_follow_status=?"
        params.append(status)
    sql += " ORDER BY scraped_at DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    with closing(_connect()) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def update_scraped_user_status(scraped_id: int, status: str):
    with closing(_connect()) as conn:
        conn.execute(
            "UPDATE scraped_users SET mass_follow_status=? WHERE id=?",
            (status, scraped_id),
        )
        conn.commit()


def count_scraped_users(source_username: str = None) -> dict:
    """Used by the dashboard: returns counts grouped by status."""
    sql = "SELECT mass_follow_status AS s, COUNT(*) AS n FROM scraped_users"
    params = []
    if source_username:
        sql += " WHERE source_username=?"
        params.append(source_username)
    sql += " GROUP BY mass_follow_status"
    with closing(_connect()) as conn:
        rows = conn.execute(sql, params).fetchall()
    out = {"pending": 0, "followed": 0, "skipped": 0, "failed": 0}
    for r in rows:
        out[r["s"]] = r["n"]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Recent log lines (for the dashboard live feed)
# ─────────────────────────────────────────────────────────────────────────────

def get_recent_actions(limit: int = 50):
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM actions_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────────────────────────────────────
# Self-test
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    init_db()
    print(f"DB initialized at {DB_PATH}")
    with closing(_connect()) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()]
    print(f"Tables: {tables}")
