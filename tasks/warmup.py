"""
Warmup phase — feed-based, per-account-random session.

Earlier versions visited a fixed WARMUP_TARGETS list, which meant every
account followed the same 5 people in the same order — a clear cross-
account fingerprint AND the source of the constant "no-like-svg" log
spam (profile grid pages don't render Like SVGs).

This version lives entirely on the home feed:

  - The bot scrolls the feed with mood-based cadence (same _MOODS as before)
  - Each tick rolls independent probabilities for: like, save, follow the
    author of the visible post, AI-comment via Grok on the visible post
  - All actions are db.can_perform()-gated so daily caps still apply
  - Follow targets are different per account because each IG feed is
    personalized by the account's existing graph

Brief constraint reminder: warmup is "browse-only" in the sense that we
don't POST new content. Likes / follows / comments DO count toward daily
caps via _on_action(), so the cap is still the hard ceiling.
"""
from __future__ import annotations

import random
import time

import data.db as db
from config import (
    WARMUP_DURATION,
    WARMUP_LIKES_MIN,
    WARMUP_LIKES_MAX,
    WARMUP_MAX_FOLLOWS,
    WARMUP_FOLLOW_CHANCE,
    WARMUP_COMMENT_CHANCE,
    WARMUP_SAVE_CHANCE,
    UNFOLLOW_AFTER_SECONDS,
)


# ─────────────────────────────────────────────────────────────────────────────
# Mood system (unchanged shape — feed-only consumers)
# ─────────────────────────────────────────────────────────────────────────────

_MOODS = [
    {
        "name": "casual",
        "scroll_min": 250, "scroll_max": 600,
        "read_chance": 0.25, "read_min": 2, "read_max": 7,
        "like_chance": 0.10,
        "gap_min": 1.0,  "gap_max": 3.5,
    },
    {
        "name": "engaged",
        "scroll_min": 150, "scroll_max": 400,
        "read_chance": 0.45, "read_min": 4, "read_max": 12,
        "like_chance": 0.18,
        "gap_min": 2.0,  "gap_max": 6.0,
    },
    {
        "name": "fast",
        "scroll_min": 500, "scroll_max": 1000,
        "read_chance": 0.08, "read_min": 1, "read_max": 3,
        "like_chance": 0.05,
        "gap_min": 0.3,  "gap_max": 1.5,
    },
    {
        "name": "distracted",
        "scroll_min": 300, "scroll_max": 700,
        "read_chance": 0.15, "read_min": 8, "read_max": 25,
        "like_chance": 0.07,
        "gap_min": 3.0,  "gap_max": 10.0,
    },
]


def pick_mood(rng=None):
    """Pick a mood. Per-account rng biases toward one preferred mood (3×
    weight) so each account has a consistent feel."""
    if rng is None:
        return random.choice(_MOODS)
    preferred = rng.randint(0, len(_MOODS) - 1)
    weights = [3 if i == preferred else 1 for i in range(len(_MOODS))]
    return random.choices(_MOODS, weights=weights, k=1)[0]


def _new_mood():
    """Re-export under the Threads-bot name for any importer that still
    expects the symbol."""
    return random.choice(_MOODS)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def run_warmup(bot, follow_list=None):
    """Execute the feed-based warmup session.

    If `follow_list` is non-empty, the warmup first does a "priority
    follow" pass that visits each handle in the list and follows them
    (subject to the daily cap). These are accounts the operator wants
    EVERY bot to follow — e.g. the main brand profile, partner
    creators, etc. After the priority pass the warmup falls back to its
    normal feed-based behavior, picking different follow targets per
    account from each one's personalized feed.
    """
    log = bot.log
    api_key = _get_llm_api_key()

    # Track all handles we've targeted in this session so the priority
    # pass and the feed-based follow loop don't double-target the same
    # account. Initialized empty; both code paths add to it.
    followed_this_session: set = set()

    # ── Priority follow pass (operator-curated list) ──────────────────
    priority_done = 0
    if follow_list:
        priority_done = _priority_follow_pass(
            bot, follow_list, followed_this_session,
        )

    bot.go_home()
    time.sleep(random.uniform(2, 4))

    # Planned likes per warmup is "roughly" — likes happen probabilistically
    # so we report at the end. WARMUP_LIKES_MIN/MAX still gates the soft
    # ambition: we aim for a like volume in that range over the session.
    target_likes = random.randint(WARMUP_LIKES_MIN, WARMUP_LIKES_MAX) * 3
    plan = {
        "likes":    {"planned": target_likes,           "done": 0, "failed": 0, "skipped": 0},
        # Pre-credit priority-pass follows so the WARMUP_MAX_FOLLOWS cap
        # check on the feed-based path counts them too. The summary at
        # the end of the session shows the combined total.
        "follows":  {"planned": WARMUP_MAX_FOLLOWS,     "done": priority_done, "failed": 0, "skipped": 0},
        "comments": {"planned": "auto",                 "done": 0, "failed": 0, "skipped": 0},
        "saves":    {"planned": "auto",                 "done": 0, "failed": 0, "skipped": 0},
    }
    log.info(
        f"[{bot.username}] Warmup plan (feed-based): "
        f"~{WARMUP_DURATION // 60} min of browse, "
        f"follow up to {WARMUP_MAX_FOLLOWS} feed authors, "
        f"AI-comment + save opportunistically. "
        f"per-tick chances: follow={WARMUP_FOLLOW_CHANCE}, "
        f"comment={WARMUP_COMMENT_CHANCE}, save={WARMUP_SAVE_CHANCE}"
    )
    if not api_key:
        log.info(
            f"[{bot.username}] No Grok key set — AI comments disabled "
            f"(likes + follows still on)"
        )

    end_time = time.time() + WARMUP_DURATION
    mood = pick_mood(bot.rng)
    mood_ticks = 0
    mood_shift_at = random.randint(4, 8)

    # `followed_this_session` was initialized above so the priority pass
    # and the feed-based pass share dedup state — a handle followed in
    # the priority pass won't be re-targeted if it surfaces in the feed.

    try:
        while time.time() < end_time:
            try:
                # ── Mood shift ────────────────────────────────────────
                mood_ticks += 1
                if mood_ticks >= mood_shift_at:
                    mood = pick_mood(bot.rng)
                    mood_ticks = 0
                    mood_shift_at = random.randint(4, 8)
                    log.info(f"[{bot.username}]   Mood → {mood['name']}")

                # ── Scroll + dwell ────────────────────────────────────
                scroll_px = random.randint(mood["scroll_min"], mood["scroll_max"])
                bot.driver.execute_script(f"window.scrollBy(0, {scroll_px});")

                if random.random() < mood["read_chance"]:
                    time.sleep(random.uniform(mood["read_min"], mood["read_max"]))
                else:
                    time.sleep(random.uniform(mood["gap_min"], mood["gap_max"]))

                # ── Action rolls — each independent ───────────────────

                # Like (mood-modulated). On success we also roll a small
                # post-like bonus save — real users frequently bookmark
                # what they just liked, so co-occurring like+save is the
                # most natural pattern. The lower 15% (vs the old 25%)
                # makes room for the standalone save roll below.
                if (random.random() < mood["like_chance"]
                        and db.can_perform(bot.username, "like")):
                    if bot.like_top_visible_post():
                        plan["likes"]["done"] += 1
                        bot._on_action("like", "ok", "warmup_feed")
                        if random.random() < 0.15:
                            time.sleep(random.uniform(0.6, 1.4))
                            if bot.save_top_visible_post():
                                plan["saves"]["done"] += 1
                                bot._on_action("save", "ok", "warmup_feed_post_like")
                                log.info(f"[{bot.username}]   Saved post (post-like)")
                        time.sleep(random.uniform(0.8, 1.8))

                # Standalone save — independent of like. Save isn't
                # rate-limited (no daily cap, not publicly visible to the
                # post owner) so it's the cheapest "I'm a real user"
                # signal we can emit. We DON'T gate on can_perform: save
                # isn't in the cap dict, and the 3s inter-action gap
                # would over-constrain a passive bookmark.
                if random.random() < WARMUP_SAVE_CHANCE:
                    if bot.save_top_visible_post():
                        plan["saves"]["done"] += 1
                        bot._on_action("save", "ok", "warmup_feed")
                        log.info(f"[{bot.username}]   Saved post (standalone)")
                        time.sleep(random.uniform(0.6, 1.4))

                # Follow author of the visible post
                if (plan["follows"]["done"] < WARMUP_MAX_FOLLOWS
                        and random.random() < WARMUP_FOLLOW_CHANCE
                        and db.can_perform(bot.username, "follow")):
                    _try_feed_follow(bot, plan, followed_this_session)

                # AI comment on the visible post (Grok-generated)
                if (api_key
                        and random.random() < WARMUP_COMMENT_CHANCE
                        and db.can_perform(bot.username, "comment")):
                    _try_feed_ai_comment(bot, api_key, plan)

            except Exception as e:
                err = str(e)
                # Unrecoverable browser death — let the worker catch it.
                if any(k in err for k in (
                    "invalid session id", "not connected to DevTools",
                    "disconnected", "no such window",
                )):
                    log.error(f"[{bot.username}] Browser session lost mid-warmup")
                    _log_plan_summary(bot, plan)
                    raise
                from core.bot import CheckpointDetected
                if isinstance(e, CheckpointDetected):
                    raise
                log.debug(f"[{bot.username}]   warmup tick error: {e}")
                time.sleep(2)
    finally:
        _log_plan_summary(bot, plan)
        log.info(f"[{bot.username}] Warmup complete")


# ─────────────────────────────────────────────────────────────────────────────
# Action helpers
# ─────────────────────────────────────────────────────────────────────────────

def _priority_follow_pass(bot, follow_list: list, followed_this_session: set) -> int:
    """Visit each handle in `follow_list` and follow them. Operator-
    curated list — these are the accounts every bot should follow
    regardless of whose personalized feed gets shown today.

    Constraints:
      - db.can_perform("follow") gates each one (daily cap is hard)
      - Already-following profiles (no Follow button) count as a no-op
      - Each handle goes into followed_this_session so the feed-based
        loop downstream won't re-target them
      - Adds to follow_queue with the standard unfollow schedule, same
        as a normal feed-based follow

    Returns the count of newly-followed accounts.
    """
    log = bot.log
    followed = 0

    log.info(
        f"[{bot.username}] ── Priority follow pass: {len(follow_list)} handle(s)"
    )

    for raw in follow_list:
        handle = (raw or "").strip().lstrip("@")
        # If the entry is a full URL, extract the trailing path segment
        if handle.startswith("http"):
            handle = handle.rstrip("/").split("/")[-1].lstrip("@")
        if not handle:
            continue

        if handle.lower() in followed_this_session:
            continue

        if not db.can_perform(bot.username, "follow"):
            log.info(f"[{bot.username}]   Follow cap reached — priority pass exiting at {followed}")
            break

        try:
            bot.go(f"{bot.BASE_URL}/{handle}/")
            time.sleep(random.uniform(2, 4))

            if bot.dry_run:
                log.info(f"[{bot.username}]   DRY_RUN: would follow @{handle}")
                bot._on_action("follow", "skipped", f"dry_run:{handle}")
                followed_this_session.add(handle.lower())
                continue

            ok = bot.click_follow_on_profile()
            followed_this_session.add(handle.lower())
            if ok:
                followed += 1
                try:
                    db.add_to_follow_queue(
                        bot.username, [handle], UNFOLLOW_AFTER_SECONDS,
                    )
                except Exception as e:
                    log.debug(f"[{bot.username}] follow_queue insert failed: {e}")
                bot._on_action("follow", "ok", f"priority:{handle}")
                log.info(f"[{bot.username}]   ✓ Followed @{handle} (priority)")
            else:
                # Most common cause here: already following, button reads
                # "Following". Not actually a failure — log accordingly.
                log.info(
                    f"[{bot.username}]   @{handle} — no Follow button "
                    f"(already followed or private)"
                )

            # Gap before the next priority follow — same range as a
            # normal feed-based follow so we don't burst-follow.
            time.sleep(random.uniform(6, 14))

        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                # Already in cooldown — let the worker handle it.
                raise
            log.warning(f"[{bot.username}]   Priority follow error @{handle}: {e}")

    log.info(f"[{bot.username}] ── Priority pass complete: {followed} new follow(s)")
    return followed


def _try_feed_follow(bot, plan: dict, followed_this_session: set) -> None:
    """Follow the author of the topmost visible feed post. Updates plan
    counters in-place. Logs at INFO so the user can see follow roll
    activity in the live log even when nothing actually gets followed
    (no visible author, already followed, dedup, etc.)."""
    log = bot.log
    log.info(
        f"[{bot.username}] Follow roll fired — looking for visible author "
        f"(done so far: {plan['follows']['done']}/{WARMUP_MAX_FOLLOWS})"
    )

    handle_preview = bot.get_top_visible_post_author()
    if not handle_preview:
        log.info(f"[{bot.username}]   No author handle in viewport — skipping")
        plan["follows"]["skipped"] += 1
        return
    if handle_preview.lower() in followed_this_session:
        log.info(
            f"[{bot.username}]   Already touched @{handle_preview} this session "
            f"— skipping"
        )
        plan["follows"]["skipped"] += 1
        return

    ok, handle = bot.follow_top_visible_post_author()
    if ok and handle:
        # Track BOTH success AND failed-after-targeting so we don't
        # re-attempt the same handle on subsequent rolls — saves time
        # and avoids hammering one profile.
        followed_this_session.add(handle.lower())
        plan["follows"]["done"] += 1
        try:
            db.add_to_follow_queue(
                bot.username, [handle], UNFOLLOW_AFTER_SECONDS,
            )
        except Exception as e:
            log.debug(f"[{bot.username}] follow_queue insert failed: {e}")
        bot._on_action("follow", "ok", f"feed_author:{handle}")
        log.info(
            f"[{bot.username}] ✓ Followed feed author @{handle} "
            f"({plan['follows']['done']}/{WARMUP_MAX_FOLLOWS})"
        )
    elif handle:
        # Author was found but the follow click didn't land (already
        # followed per inline state, no Follow button on profile, etc).
        # Add to session set so we don't keep re-trying the same handle.
        followed_this_session.add(handle.lower())
        plan["follows"]["failed"] += 1
        log.info(
            f"[{bot.username}]   Follow attempt on @{handle} didn't land "
            f"— counted as failed"
        )


def _try_feed_ai_comment(bot, api_key: str, plan: dict) -> None:
    """Open the topmost visible post in modal view, extract its content,
    ask Grok for a persona-flavored comment, post it, close the modal.

    Failure modes are all soft: a missing modal, an empty Grok response,
    or a non-submitting Post button each return early without raising.
    We still update plan counters so the user can see a "tried 4, posted 2"
    breakdown in the summary.
    """
    log = bot.log

    # Open the post as a modal so the feed stays mounted behind it.
    post_url = bot.open_top_visible_post_modal()
    if not post_url:
        plan["comments"]["skipped"] += 1
        return

    try:
        # Reuse the engagement helpers — same scraping + LLM prompt that
        # backs the outreach-comments flow.
        from tasks.engagement import (
            _extract_post_context, _generate_ai_comment,
            _click_comment_post_button,
        )

        context = _extract_post_context(bot)
        if not context:
            log.debug(f"[{bot.username}] AI comment: no context extracted, skipping")
            plan["comments"]["skipped"] += 1
            return

        comment = _generate_ai_comment(api_key, context)
        if not comment:
            log.debug(f"[{bot.username}] AI comment: Grok returned empty")
            plan["comments"]["skipped"] += 1
            return

        log.info(f"[{bot.username}]   AI comment: {comment[:80]}")

        # IG's comment input in the modal can be EITHER a <textarea> (the
        # collapsed state, before focus) OR a <div contenteditable> (the
        # expanded compose state, after focus). Clicking the collapsed
        # textarea sometimes makes IG unmount it and remount the
        # contenteditable div — which is exactly when our cached textbox
        # reference goes stale. _find_modal_comment_box re-resolves the
        # element on every call so the next read always sees the live one.
        if bot.dry_run:
            log.info(f"[{bot.username}]   DRY_RUN: would post AI comment")
            bot._on_action("comment", "skipped", f"dry_run:{post_url}")
            plan["comments"]["skipped"] += 1
            return

        # Initial focus click — this is the click that often causes the
        # element swap. We don't care about its return value; we just need
        # IG to put the box into its expanded compose state.
        tb = _find_modal_comment_box(bot, timeout=6)
        if tb is None:
            log.debug(f"[{bot.username}] AI comment: textbox not found")
            plan["comments"]["failed"] += 1
            return
        try:
            tb.click()
        except Exception:
            # Already-stale on first contact: IG remounted before we got
            # there. The re-resolve right below picks up the new element.
            pass
        time.sleep(random.uniform(0.6, 1.1))

        # Re-resolve the live textbox AFTER the focus click. This is the
        # element we'll actually paste into.
        textbox = _find_modal_comment_box(bot, timeout=6)
        if textbox is None:
            log.debug(f"[{bot.username}] AI comment: textbox vanished after focus")
            plan["comments"]["failed"] += 1
            return

        # Paste with one retry on stale: paste_text grabs the element
        # again internally for send_keys fallback, but a stale reference
        # at the outer level still raises. Catch it and re-resolve once.
        if not _paste_with_stale_retry(bot, textbox, comment):
            log.debug(f"[{bot.username}] AI comment: paste failed after retry")
            plan["comments"]["failed"] += 1
            return

        # Refetch one more time before dispatching events / hunting for
        # the Post button — by now the React tree has settled into its
        # final shape and we want the freshest reference.
        textbox = _find_modal_comment_box(bot, timeout=3) or textbox

        # Fire input events so IG's React state enables the Post button
        try:
            bot.driver.execute_script("""
                arguments[0].dispatchEvent(new InputEvent('input',
                    {bubbles: true, inputType: 'insertText'}));
                arguments[0].dispatchEvent(new Event('change', {bubbles: true}));
            """, textbox)
        except Exception:
            pass

        time.sleep(random.uniform(1.5, 3.0))

        submitted = _click_comment_post_button(bot, textbox)
        if submitted:
            plan["comments"]["done"] += 1
            bot._on_action("comment", "ok", f"warmup_feed:{post_url}")
            log.info(
                f"[{bot.username}] AI comment posted ({plan['comments']['done']})"
            )
            # Brief dwell after submission — mimics "did it post?" pause
            time.sleep(random.uniform(2, 4))
        else:
            plan["comments"]["failed"] += 1
            bot._on_action("comment", "failed", post_url)

    finally:
        # Always close the modal so the warmup loop can resume scrolling
        # the feed. Discovery mode learned this the hard way — leaving
        # the modal open turns the next "click visible post" into a
        # comment-inside-modal click, which is not what we want.
        try:
            bot.close_post_modal()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Modal comment textbox helpers
# ─────────────────────────────────────────────────────────────────────────────

# Both candidates exist on different IG layouts — textarea is the
# collapsed pre-focus state, contenteditable div is the expanded compose
# state. We probe both and take whichever is live + visible.
_COMMENT_BOX_XPATHS = (
    '//textarea[@aria-label="Add a comment…"]',
    '//textarea[@aria-label="Add a comment..."]',
    '//textarea[contains(@aria-label, "Add a comment")]',
    '//div[@role="textbox" and @contenteditable="true" and '
    'contains(@aria-label, "Add a comment")]',
    '//div[@role="textbox" and @contenteditable="true" and '
    'contains(@aria-label, "comment")]',
    '//div[@role="dialog"]//div[@role="textbox" and @contenteditable="true"]',
    '//form//textarea',
)


def _find_modal_comment_box(bot, timeout: float = 6.0):
    """Re-resolve the live comment textbox inside the open post modal.

    Why we re-fetch on every call: clicking the collapsed textarea
    triggers IG to swap it for an expanded contenteditable div, which
    invalidates our previous reference (StaleElementReferenceException).
    Cheaper to refind than to set up a MutationObserver.

    Iterates the candidate xpaths and returns the first element that is
    both attached AND visible. Returns None if nothing usable was found
    within `timeout` seconds.
    """
    from selenium.webdriver.common.by import By
    deadline = time.time() + timeout
    while time.time() < deadline:
        for xpath in _COMMENT_BOX_XPATHS:
            try:
                for el in bot.driver.find_elements(By.XPATH, xpath):
                    try:
                        if el.is_displayed() and el.is_enabled():
                            return el
                    except Exception:
                        # Element vanished between find and is_displayed —
                        # ignore and try the next candidate.
                        continue
            except Exception:
                continue
        time.sleep(0.25)
    return None


def _paste_with_stale_retry(bot, textbox, message: str) -> bool:
    """Paste `message` into `textbox`, retrying once with a fresh element.

    paste_text swallows StaleElementReferenceException internally and
    falls back to send_keys on the SAME stale element, which also fails.
    The net effect is paste_text returns False (or True without the text
    actually landing) and the comment silently never posts.

    This wrapper:
      1. Calls paste_text once with the caller's element
      2. Verifies the text actually landed (textbox value or .text non-empty)
      3. If not, re-resolves the textbox from the DOM and tries again

    Returns True only when we can confirm text is in the box.
    """
    if _try_paste_and_verify(bot, textbox, message):
        return True
    # First attempt failed or didn't stick — re-resolve and retry once.
    fresh = _find_modal_comment_box(bot, timeout=3)
    if fresh is None:
        return False
    return _try_paste_and_verify(bot, fresh, message)


def _try_paste_and_verify(bot, textbox, message: str) -> bool:
    """Single paste attempt + verification. Returns True only when text
    is observably in the box."""
    try:
        bot.paste_text(textbox, message)
    except Exception as e:
        bot.log.debug(f"[{bot.username}] paste raised {type(e).__name__}: {e}")
        return False

    # Verify. Both <textarea> (use .get_property('value')) and
    # contenteditable <div> (use .text) need to be checked.
    try:
        value = (textbox.get_property("value") or "").strip()
    except Exception:
        value = ""
    if not value:
        try:
            value = (textbox.text or "").strip()
        except Exception:
            value = ""
    # Some IG layouts render the typed text in a child <span>. As a last
    # resort poll innerText via JS — works for both element types.
    if not value:
        try:
            value = (bot.driver.execute_script(
                "return (arguments[0].value || arguments[0].innerText || '').trim();",
                textbox,
            ) or "").strip()
        except Exception:
            value = ""
    # Match conservatively — we just want SOME content to have landed.
    return bool(value) and len(value) >= max(1, min(8, len(message) // 4))


# ─────────────────────────────────────────────────────────────────────────────
# LLM key resolution + logging
# ─────────────────────────────────────────────────────────────────────────────

def _get_llm_api_key() -> str:
    """Return the current Grok key, reading dynamically from config so
    Settings updates take effect without reimporting modules."""
    try:
        import config as _c
        return (
            getattr(_c, "LLM_API_KEY", "")
            or getattr(_c, "GEMINI_API_KEY", "")
            or ""
        )
    except Exception:
        return ""


def _log_phase_result(bot, phase_name: str, result: dict) -> None:
    planned = result.get("planned", "?")
    done    = result.get("done", 0)
    failed  = result.get("failed", 0)
    skipped = result.get("skipped", 0)
    if failed == 0 and skipped == 0:
        status = "✓"
    elif done > 0:
        status = "~"
    else:
        status = "✗"
    bot.log.info(
        f"[{bot.username}] Phase '{phase_name}': "
        f"{done}/{planned} done, {failed} failed, {skipped} skipped {status}"
    )


def _log_plan_summary(bot, plan: dict) -> None:
    bot.log.info(f"[{bot.username}] ── Warmup summary ────────────────")
    for key, val in plan.items():
        if isinstance(val, dict):
            _log_phase_result(bot, key, val)
    bot.log.info(f"[{bot.username}] ──────────────────────────────────")
