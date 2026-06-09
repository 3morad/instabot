"""
Mass DM — send a templated message to scraped+followed users.

This is the HIGHEST-RISK action the bot performs. Instagram flags mass DM
faster than any other action — sending the same string 20× in an hour is
the single most reliable way to trigger an action block or shadowban.

Safety constraints in this module:

  1. Eligibility: ONLY DMs scraped_users where mass_follow_status='followed'.
     People we follow are warmer signals than strangers — IG weights this
     in spam detection.

  2. Daily cap: db.DAILY_CAPS['dm'] = 15. Cannot be raised from a preset
     (same protection as the other caps). Enforced via db.can_perform.

  3. Inter-DM delay: configurable; default 5-15 MINUTES between sends. Real
     people don't DM 15 strangers in an hour — they DM 3, do something
     else, then DM 2 more.

  4. Template variation: bot picks from content/dm_messages.txt at random
     per send. Caller is encouraged to provide 6+ distinct templates so the
     same exact string doesn't repeat within a 24h window.

  5. Action-block detection: every DM action runs detect_any() after sending.
     If IG throws a block modal, the worker exits to cooldown immediately —
     no retry, no continuation through the remaining candidates.

  6. Skipped accounts: profiles without a visible Message button (DMs
     gated, business accounts) are marked 'skipped' so we never retry them.

NONE of the above protects against IG's broader spam heuristics. If you
crank the cap high or shorten the gap, you WILL get accounts flagged.
"""
from __future__ import annotations

import os
import random
import time

import data.db as db
from tasks.checkpoints import detect_any


CONTENT_DIR = os.path.join(os.path.dirname(__file__), "..", "content")
DM_TEMPLATES_FILE = os.path.join(CONTENT_DIR, "dm_messages.txt")

# Inter-DM gap. Seconds, not minutes — but in MINUTE-scale values.
# Default 5-15 min means at the daily cap of 15 DMs, a full day's batch
# takes 1.5-4 hours, naturally distributed across the awake window.
DM_GAP_MIN_SECONDS = 5 * 60
DM_GAP_MAX_SECONDS = 15 * 60


def load_dm_templates() -> list:
    """Load the user's DM message bank. Strips blank/comment lines."""
    if not os.path.exists(DM_TEMPLATES_FILE):
        return []
    with open(DM_TEMPLATES_FILE, "r", encoding="utf-8") as f:
        return [
            line.strip() for line in f
            if line.strip() and not line.strip().startswith("#")
        ]


def run_mass_dm(bot, max_count: int = 10, stop_event=None) -> int:
    """Send DMs to up to max_count followed-but-not-yet-DM'd scraped users.

    Returns count of successful sends. Halts early on:
      - daily DM cap reached (db.can_perform('dm') = False)
      - no templates configured (content/dm_messages.txt empty)
      - CheckpointDetected raised (worker propagates, account flips to
        cooldown / needs_verification)
      - cooperative `stop_event` set (multiprocessing.Event). With 5-15min
        gaps between DMs, a non-cooperative stop would mean a user could
        Stop the campaign and watch the worker sleep for 14 more minutes
        before exiting — unacceptable. We use Event.wait() so the gap
        is interruptible.
    """
    log = bot.log
    templates = load_dm_templates()
    if not templates:
        log.warning(
            f"[{bot.username}] Mass DM: no templates in content/dm_messages.txt"
        )
        return 0

    candidates = db.get_dm_candidates(bot.username, limit=max_count * 3)
    if not candidates:
        log.info(
            f"[{bot.username}] Mass DM: no eligible candidates "
            f"(need mass_follow_status='followed' + dm_status='pending')"
        )
        return 0

    log.info(
        f"[{bot.username}] Mass DM: {len(candidates)} eligible candidates, "
        f"will send up to {max_count}, daily cap remaining: "
        f"{db.DAILY_CAPS['dm'] - db.get_daily_counts(bot.username)['dm']}"
    )

    # Shuffle so different accounts don't DM the same handles in the
    # same order — looks more like independent users.
    random.shuffle(candidates)

    sent = 0
    for row in candidates:
        if sent >= max_count:
            break
        # Cooperative stop check at iteration boundary
        if stop_event is not None and stop_event.is_set():
            log.info(
                f"[{bot.username}] Mass DM stop requested — exiting at "
                f"{sent}/{max_count}"
            )
            break
        if not db.can_perform(bot.username, "dm"):
            log.info(
                f"[{bot.username}] Mass DM stopped — daily DM cap reached "
                f"at {sent}/{max_count}"
            )
            break

        target = (row.get("scraped_username") or "").lstrip("@")
        if not target:
            db.mark_dm_sent(row["id"], "skipped")
            continue

        message = random.choice(templates)
        ok = _send_dm_to_user(bot, target, message)

        if ok == "sent":
            db.mark_dm_sent(row["id"], "sent")
            bot._on_action("dm", "ok", f"{target}: {message[:40]}")
            sent += 1
            log.info(
                f"[{bot.username}] DM sent to @{target} ({sent}/{max_count}): "
                f"{message[:50]}"
            )
        elif ok == "no_message_button":
            # DMs not available (private/business) — don't retry
            db.mark_dm_sent(row["id"], "skipped")
            bot._on_action("dm", "skipped", f"{target}: no message button")
            log.info(f"[{bot.username}] @{target} not DMable — skipped")
        else:
            db.mark_dm_sent(row["id"], "failed")
            bot._on_action("dm", "failed", target)
            log.warning(f"[{bot.username}] DM to @{target} failed: {ok}")

        # Post-action checkpoint scan — IG's DM-spam block fires
        # immediately after a flagged send.
        detect_any(bot, raise_on_match=True)

        # Inter-DM gap — long by design. See module docstring.
        # Use stop_event.wait() so the user can interrupt mid-gap without
        # waiting up to 15 minutes for time.sleep to return.
        if sent < max_count and db.can_perform(bot.username, "dm"):
            gap = random.randint(DM_GAP_MIN_SECONDS, DM_GAP_MAX_SECONDS)
            log.info(
                f"[{bot.username}] Next DM in {gap//60} min "
                f"(progress: {sent}/{max_count})"
            )
            if stop_event is not None:
                if stop_event.wait(gap):
                    log.info(
                        f"[{bot.username}] Mass DM stopped during gap "
                        f"at {sent}/{max_count}"
                    )
                    break
            else:
                time.sleep(gap)

    return sent


def _send_dm_to_user(bot, target_username: str, message: str) -> str:
    """Navigate to @target_username's profile, click Message, send `message`.

    Returns:
      'sent'              — DM submitted (composer cleared after Send)
      'no_message_button' — profile doesn't expose Message (skip permanently)
      'failed'            — anything else (will be marked 'failed')

    Wrapped in try/except because we want a single bad DM to not halt the
    whole campaign — except CheckpointDetected which propagates up so
    the worker exits cleanly.
    """
    log = bot.log

    try:
        bot.go(f"{bot.BASE_URL}/{target_username}/")
    except Exception as e:
        from core.bot import CheckpointDetected
        if isinstance(e, CheckpointDetected):
            raise
        return f"nav-failed: {e}"

    time.sleep(random.uniform(2.0, 3.5))

    if bot.dry_run:
        log.info(f"[{bot.username}] DRY_RUN: would DM @{target_username}: {message[:50]}")
        return "sent"

    if not bot.click_message_button_on_profile():
        return "no_message_button"

    # Brief dwell so we don't paste-and-send within 100ms of the thread
    # opening — humans take a moment to compose
    time.sleep(random.uniform(2.5, 4.5))

    try:
        if bot.send_dm_in_open_thread(message):
            # Step back out of the DM thread so the next iteration starts
            # from a clean navigation. Esc closes the thread on /direct/
            # routes; on /direct/t/X/ it doesn't navigate away but it's
            # harmless to send.
            try:
                from selenium.webdriver.common.action_chains import ActionChains
                from selenium.webdriver.common.keys import Keys
                ActionChains(bot.driver).send_keys(Keys.ESCAPE).perform()
            except Exception:
                pass
            return "sent"
        return "send-failed"
    except Exception as e:
        from core.bot import CheckpointDetected
        if isinstance(e, CheckpointDetected):
            raise
        return f"exception: {e}"
