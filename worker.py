"""
worker.py — runs one Instagram account through its full lifecycle.

Executed as a separate process spawned by the coordinator. The function
run_account(username, adspower_id, state) is the multiprocessing entry point.

State machine:
    pending  →  setup  →  warmup  →  active  (24-hour SOP loop)
                                   ↓
                                error              → coordinator retries
                                cooldown           → coordinator skips until expired
                                needs_verification → coordinator skips entirely
                                invalid            → coordinator skips entirely

Active SOP loop tasks (each fires when its scheduled time arrives, gated by
daily caps + sleep window + cooldown):
    - posting          (1 image post per cycle, 5/day cap)
    - outreach comments
    - tier-1 follow mini-batches
    - scheduled unfollows
    - target-post scraping (replaces the Threads bot's mother-post task)

Sleep windows: each account has a deterministic 6-9h offline window per day.
While inside that window, the worker idles in 5-minute checks rather than
attempting any actions. The brief calls this "REQUIRED, not optional" — it's
the single biggest factor in not getting flagged.

Inter-action 3s gap: enforced inside db.can_perform via last_action_time.
Tasks call _on_action after every action so the gap also applies across
task boundaries (e.g. a like-then-follow combo respects the gap).
"""
import logging
import os
import random
import sys
import time
from datetime import datetime, timedelta

import data.db as db
from config import (
    GEMINI_API_KEY,  # noqa: F401  (used indirectly by tasks)
    POST_CYCLE_MIN,
    POST_CYCLE_MAX,
    OUTREACH_COMMENTS_MIN,
    OUTREACH_COMMENTS_MAX,
    WARMUP_DURATION,
    SCRAPE_INTERVAL_MIN_HOURS,
    SCRAPE_INTERVAL_MAX_HOURS,
    DRY_RUN,
)
from core.bot import InstagramBot, CheckpointDetected
from tasks.checkpoints import dismiss_login_modals
from tasks.engagement import (
    run_outreach_comments, run_follow_batch, run_due_unfollows,
)
from tasks.posting import post_image
from tasks.target_posts import run_scrape_targets
from tasks.warmup import run_warmup, pick_mood


# ─────────────────────────────────────────────────────────────────────────────
# Per-account logger
# ─────────────────────────────────────────────────────────────────────────────

def _make_logger(username):
    """Per-account log at logs/<username>.log + line-buffered stdout."""
    logs_dir = os.path.join(os.path.dirname(__file__), "logs")
    os.makedirs(logs_dir, exist_ok=True)
    log_path = os.path.join(logs_dir, f"{username}.log")

    logger = logging.getLogger(username)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    if not logger.handlers:
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(fh)

        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(
            logging.Formatter(f"[{username}] %(asctime)s %(message)s",
                              datefmt="%H:%M:%S")
        )
        try:
            # Reopen stdout in line-buffered UTF-8 so emojis don't choke the
            # console on Windows.
            ch.stream = open(sys.stdout.fileno(), mode='w', encoding='utf-8',
                             buffering=1, closefd=False)
        except Exception:
            pass
        logger.addHandler(ch)

    return logger


# ─────────────────────────────────────────────────────────────────────────────
# Tier-1 follow targets (loaded once per worker)
# ─────────────────────────────────────────────────────────────────────────────

def _load_tier1_users():
    path = os.path.join(os.path.dirname(__file__), "content", "tier1_users.txt")
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip().lstrip("@") for line in f if line.strip()]


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────────────

def run_account(username, adspower_id, state=None, mode: str = "normal"):
    """Full lifecycle for one account. Called in a child process.

    mode='normal' runs the pending→setup→warmup→active state machine.
    mode='discovery' skips state transitions entirely and runs the
    read-only feed browse + commenter scrape loop. Discovery doesn't
    modify account.state — it's a temporary, UI-triggered overlay that
    coexists with whatever state the account is in.
    """
    log = _make_logger(username)
    log.info(
        f"Worker started — username={username}, adspower_id={adspower_id}, "
        f"DRY_RUN={DRY_RUN}, mode={mode}"
    )

    # Pre-loop: clear an expired cooldown if the worker was scheduled despite
    # state='cooldown'. Coordinator already filters expired ones, but a race
    # is possible if cooldown_until ticks over right as we're spawning.
    db.clear_cooldown_if_expired(username)

    # If we're inside the daily sleep window, exit fast — coordinator will
    # respawn us when the window passes. Don't even open the browser; the
    # whole point is that the account looks dormant during those hours.
    # Applies to BOTH modes (discovery is still bot activity from IG's POV).
    if db.is_in_sleep_window(username):
        acct = db.get_account(username)
        log.info(
            f"In sleep window (start={acct.get('sleep_start_hour')}h "
            f"dur={acct.get('sleep_duration_hours')}h) — exiting until window passes"
        )
        if mode == "normal":
            db.update_account(username, state="active",
                              notes="paused for sleep window")
        return

    bot = InstagramBot(username, adspower_id, log, dry_run=DRY_RUN)

    try:
        bot.open_browser()

        if not bot.is_logged_in():
            log.error(
                "Not logged in to Instagram. Log in via the AdsPower window manually, "
                "then click Reset on this account in the GUI."
            )
            # Only mutate state in normal mode — discovery is non-destructive.
            if mode == "normal":
                db.update_account(username, state="error", notes="not logged in")
            return

        # ── DISCOVERY MODE ─────────────────────────────────────────────
        # Skip the state machine entirely. We just want to scrape.
        # Returns when sleep window onsets or checkpoint fires (both
        # handled inside the loop). No state mutation.
        if mode == "discovery":
            from tasks.discovery import run_discovery_loop
            run_discovery_loop(bot, username, log)
            return

        # ── NORMAL MODE (state machine below) ──────────────────────────
        # Resolve current state — coordinator passes the pre-'running' state
        # so we don't have to round-trip the DB just to find out where we are.
        if state is None or state == "running":
            account = db.get_account(username)
            state = account.get("state", "pending") if account else "pending"

        # Treat 'error' as a clean retry — wipe transient flags, start over.
        if state == "error":
            log.info("Account was in error state — resetting to pending for retry")
            db.update_account(
                username, state="pending", notes="", retry_count=0,
                warmup_done=0, setup_done=0, warmup_start=None,
            )
            state = "pending"

        log.info(f"Account state: {state}")

        # ── SETUP ──────────────────────────────────────────────────────
        # IG accounts are assumed pre-configured (logged in, profile pic set,
        # bio set). If you decide later you want bio editing, this is where
        # to add it. For now, setup is a no-op pass-through.
        if state == "pending":
            db.update_account(username, state="setup")
            log.info("Setup phase — dismissing any login modals")
            try:
                dismiss_login_modals(bot)
            except Exception as e:
                log.debug(f"setup modal dismissal error: {e}")
            db.update_account(
                username, setup_done=1, state="warmup",
                warmup_start=datetime.utcnow().isoformat(),
            )
            db.log_action(username, "setup", "ok")
            state = "warmup"

        # ── WARMUP ─────────────────────────────────────────────────────
        if state == "warmup":
            account = db.get_account(username)
            follow_list_name = account.get("follow_list", "")
            follow_list = (
                db.get_follow_list(follow_list_name) if follow_list_name else []
            )

            if not account.get("warmup_done"):
                # Always reset warmup_start so the full duration runs from
                # now — a stale start time from a prior crash would shrink
                # the actual warmup to zero.
                db.update_account(
                    username, warmup_start=datetime.utcnow().isoformat()
                )
                log.info(
                    f"Warmup starting — follow list: '{follow_list_name}' "
                    f"({len(follow_list)} handles)"
                )
                run_warmup(bot, follow_list=follow_list or None)
            else:
                log.info("Warmup already done — skipping to active")

            db.update_account(username, warmup_done=1, state="active")
            db.log_action(username, "warmup", "ok")
            state = "active"

        # ── ACTIVE LOOP ────────────────────────────────────────────────
        if state == "active":
            account = db.get_account(username)
            media_folder = account.get("media_folder", "")
            _run_active_loop(bot, username, log, media_folder)

    except CheckpointDetected as c:
        # State already flipped (cooldown / needs_verification) by the bot
        # or checkpoint module. Just exit cleanly — coordinator skips us
        # until the cooldown expires.
        log.error(f"Checkpoint detected — exiting worker. {c}")
        db.log_action(username, "worker", "checkpoint", str(c))

    except KeyboardInterrupt:
        log.info("Interrupted by user")

    except Exception as e:
        log.exception(f"Fatal error: {e}")
        err = str(e).lower()
        # AdsPower profile typo / deleted profile — permanent failure.
        # We still mark invalid in discovery mode because the AdsPower ID
        # being wrong is the user's data problem, not a normal-mode-only
        # state transition. But transient errors leave state alone in
        # discovery — that mode is non-destructive by design.
        if "profile not found" in err or "does not exist" in err:
            db.update_account(username, state="invalid", notes=str(e))
            log.error(f"Marked {username} invalid — fix AdsPower profile ID")
        elif mode == "normal":
            db.update_account(username, state="error", notes=str(e))
        db.log_action(username, "worker", "error", str(e))

    finally:
        try:
            bot.close_browser()
        except Exception as e:
            log.debug(f"close_browser failed: {e}")
        log.info("Worker finished")


# ─────────────────────────────────────────────────────────────────────────────
# Active SOP loop
# ─────────────────────────────────────────────────────────────────────────────

def _run_active_loop(bot, username, log, media_folder: str = ""):
    """24-hour SOP: schedule each task type at its own cadence, fire when
    the scheduled time passes AND caps allow. Sleeps lightly between checks."""
    tier1_users = _load_tier1_users()

    next_post_time      = datetime.utcnow() + timedelta(seconds=random.randint(60, 300))
    next_comment_time   = _random_comment_time()
    next_follow_time    = datetime.utcnow() + timedelta(minutes=random.randint(20, 40))
    next_unfollow_check = datetime.utcnow() + timedelta(minutes=10)
    next_scrape_time    = _random_scrape_time()

    log.info("Entering active SOP loop")
    _log_caps(bot, log)

    while True:
        # Sleep window — pause everything until it passes. We poll every 5
        # minutes during the window so the worker is responsive to a manual
        # state flip from the GUI.
        if db.is_in_sleep_window(username):
            log.info(f"[{username}] Sleep window active — idling 5 min")
            time.sleep(300)
            continue

        # Cooldown — should never reach here normally because the bot raises
        # CheckpointDetected the moment a block is seen, but if the coordinator
        # respawned us right after expiry, a quick recheck doesn't hurt.
        if db.is_in_cooldown(username):
            log.info(f"[{username}] In cooldown — idling 5 min")
            time.sleep(300)
            continue

        now = datetime.utcnow()

        # ── Posting (1 image per cycle, 5/day hard cap) ────────────────
        if now >= next_post_time:
            if db.can_perform(username, "post"):
                log.info(f"[{username}] Scheduled post firing")
                _post_one_image(bot, media_folder)
            else:
                log.info(f"[{username}] Post cap reached — skipping cycle")
            interval = random.randint(POST_CYCLE_MIN, POST_CYCLE_MAX)
            next_post_time = now + timedelta(seconds=interval)
            log.info(f"[{username}] Next post check in ~{interval//60}m")

        # ── Outreach comments (every 2-6h) ─────────────────────────────
        if now >= next_comment_time:
            counts = db.get_daily_counts(username)
            planned = random.randint(OUTREACH_COMMENTS_MIN, OUTREACH_COMMENTS_MAX)
            log.info(
                f"[{username}] Outreach plan: {planned} comments "
                f"(done today: {counts['comment']})"
            )
            run_outreach_comments(bot, counts["comment"])
            next_comment_time = _random_comment_time()

        # ── Follow mini-batch (1-3 every 20-50 min) ────────────────────
        if now >= next_follow_time and tier1_users:
            mini_size = random.randint(1, min(3, len(tier1_users)))
            mini_batch = random.sample(tier1_users, mini_size)
            log.info(f"[{username}] Mini-follow: {mini_size} tier-1 user(s)")
            run_follow_batch(bot, mini_batch)
            gap = random.randint(20, 50)
            next_follow_time = now + timedelta(minutes=gap)
            log.info(f"[{username}] Next follow check in {gap}m")

        # ── Unfollow due ───────────────────────────────────────────────
        if now >= next_unfollow_check:
            run_due_unfollows(bot)
            next_unfollow_check = now + timedelta(minutes=15)

        # ── Target-post scraping (every 4-8h) ──────────────────────────
        if now >= next_scrape_time:
            targets = db.get_target_posts(username)
            if targets:
                log.info(
                    f"[{username}] Scraping commenters from {len(targets)} "
                    f"configured target post(s)"
                )
                try:
                    run_scrape_targets(bot, max_posts=1)
                except CheckpointDetected:
                    raise
                except Exception as e:
                    log.warning(f"[{username}] Scrape error: {e}")
            else:
                log.info(f"[{username}] No target posts configured — skipping scrape")
            next_scrape_time = _random_scrape_time()

        # ── Idle (mood-based feed scroll) ──────────────────────────────
        _idle_scroll(bot, seconds=random.randint(30, 90))


def _post_one_image(bot, media_folder):
    """Wrapper around tasks.posting.post_image so the active loop body stays
    readable. Catches non-checkpoint exceptions so a single bad post doesn't
    take down the whole loop."""
    try:
        return post_image(bot, media_folder=media_folder)
    except CheckpointDetected:
        raise
    except Exception as e:
        bot.log.warning(f"[{bot.username}] post_image raised: {e}")
        return False


def _idle_scroll(bot, seconds=60):
    """Mood-based light scroll between SOP actions. Catches its own exceptions
    because a transient idle failure shouldn't crash the worker."""
    try:
        mood = pick_mood(bot.rng)
        bot.go_home()
        end = time.time() + seconds
        while time.time() < end:
            try:
                bot.scroll_down(random.randint(mood["scroll_min"], mood["scroll_max"]))
                if random.random() < mood["read_chance"]:
                    time.sleep(random.uniform(mood["read_min"], mood["read_max"]))
                else:
                    time.sleep(random.uniform(mood["gap_min"], mood["gap_max"]))
            except Exception:
                time.sleep(2)
    except CheckpointDetected:
        raise
    except Exception as e:
        bot.log.warning(f"[{bot.username}] idle_scroll error: {e}")


def _random_comment_time():
    return datetime.utcnow() + timedelta(hours=random.uniform(2, 6))


def _random_scrape_time():
    return datetime.utcnow() + timedelta(
        hours=random.uniform(SCRAPE_INTERVAL_MIN_HOURS, SCRAPE_INTERVAL_MAX_HOURS)
    )


def _log_caps(bot, log):
    """Log how much of each daily budget remains. Helpful when debugging
    "why isn't this account doing anything"."""
    rem = db.cap_remaining(bot.username)
    log.info(
        f"[{bot.username}] Daily caps remaining — "
        f"posts: {rem['post']}, follows: {rem['follow']}, "
        f"unfollows: {rem['unfollow']}, likes: {rem['like']}, "
        f"comments: {rem['comment']}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# CLI for single-account testing: python worker.py <username> <adspower_id>
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: python worker.py <username> <adspower_id>")
        sys.exit(1)
    db.init_db()
    run_account(sys.argv[1], sys.argv[2])
