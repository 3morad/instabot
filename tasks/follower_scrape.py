"""
Follower-list scraping — analogous to tasks/target_posts.py but harvests
from a profile's "followers" modal instead of a post's comment section.

User flow:
  1. User adds target profile URLs to target_profiles (Targets tab → Profiles)
  2. Bot visits each target profile (least-recently-scraped first)
  3. Clicks "N followers" → IG opens the followers modal (role=dialog)
  4. Scrolls the modal's inner list to lazy-load more entries
  5. Extracts (username, display_name) pairs from the dialog's anchors
  6. Filters via Gemini for American-likely handles (configurable)
  7. Inserts new rows into scraped_users (UNIQUE constraint dedups across
     sources — a handle scraped from a post comment AND from a follower
     list will only exist once)

Storage note: scraped_users.target_post_url is reused to hold the source
profile URL for follower-sourced rows. Same column, different content —
the prefix tells you which surface it came from (we don't add a separate
column to keep the existing UI code/queries unchanged).

Caps: scraping is read-only, not counted against any daily budget. Sleep
windows still apply at the worker level.
"""
from __future__ import annotations

import random
import time

import data.db as db
from tasks.engagement import filter_american_names
from tasks.checkpoints import detect_any
from tasks.target_posts import (
    _extract_commenters,
    _load_more_comments,
    _scroll_comments_panel,
    _click_view_all_comments,
    MAX_COMMENTS_PER_POST,
    SCRAPE_TIMEOUT_SECONDS,
)


# How many scroll passes to make in the followers modal per visit. 5
# passes typically loads ~150-300 followers depending on connection
# speed. Higher → more coverage per visit but each visit takes longer.
FOLLOWERS_SCROLL_PASSES = 6

# Per-visit hard cap on commenters to insert into scraped_users. Prevents
# a single visit to a celebrity account (1M+ followers) from balloon-
# inserting tens of thousands of rows in one go.
FOLLOWERS_MAX_PER_VISIT = 500


# ─────────────────────────────────────────────────────────────────────────────
# Public entry points
# ─────────────────────────────────────────────────────────────────────────────

def run_scrape_target_profiles(bot, max_profiles: int = 1) -> int:
    """Scrape followers from up to `max_profiles` target_profiles rows,
    least-recently-scraped first.

    Mirrors tasks.target_posts.run_scrape_targets in shape so a future
    refactor could unify them. Returns the total number of NEW rows
    inserted into scraped_users across all visited profiles.
    """
    log = bot.log
    total_new = 0

    for _ in range(max_profiles):
        target = db.get_least_recently_scraped_profile(bot.username)
        if not target:
            log.info(f"[{bot.username}] No target profiles configured")
            return total_new

        profile_url = target["profile_url"]
        log.info(f"[{bot.username}] Scraping followers from: {profile_url}")

        try:
            new_count = scrape_followers_at(bot, profile_url)
            db.mark_profile_scraped(target["id"])
            db.log_action(
                bot.username, "scrape_followers", "ok",
                f"{new_count} new from {profile_url}",
            )
            log.info(
                f"[{bot.username}] Followers scrape done: +{new_count} new"
            )
            total_new += new_count
        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(
                f"[{bot.username}] Followers scrape error on {profile_url}: {e}"
            )
            db.log_action(
                bot.username, "scrape_followers", "failed", str(e),
            )

        # Brief gap between profiles if max_profiles > 1
        time.sleep(random.uniform(20, 45))

    return total_new


def scrape_followers_at(bot, profile_url: str, stop_event=None) -> int:
    """Open `profile_url`'s followers modal, scroll, scrape, filter,
    persist. Returns NEW row count (dedup'd by DB UNIQUE).

    Can be called directly from the UI ("Scrape Followers Now" button)
    or from run_scrape_target_profiles via the active loop.

    Cooperative stop: a single scrape session is short (usually <2 min),
    so we only check stop_event at the top — once we've started reading
    the modal we let it finish so we don't leave half-loaded UI state.
    """
    log = bot.log

    if stop_event is not None and stop_event.is_set():
        log.info(f"[{bot.username}] Follower scrape skipped — stop requested")
        return 0

    if not bot.open_followers_modal(profile_url):
        log.info(
            f"[{bot.username}] Could not open followers modal for {profile_url} "
            f"— skipping (account may be private, or DMs/followers gated)"
        )
        return 0

    # Scroll-load. The bot helper bails early when no new entries appear.
    final_count = bot.scroll_followers_modal(passes=FOLLOWERS_SCROLL_PASSES)
    log.info(
        f"[{bot.username}]   Followers modal loaded — "
        f"{final_count} anchor(s) visible"
    )

    pairs = bot.extract_followers_from_modal()
    if not pairs:
        log.info(f"[{bot.username}]   No followers extracted from {profile_url}")
        bot.close_followers_modal()
        return 0

    # Cap per-visit so a single celebrity profile doesn't dump 10k rows
    if len(pairs) > FOLLOWERS_MAX_PER_VISIT:
        log.info(
            f"[{bot.username}]   Capping to {FOLLOWERS_MAX_PER_VISIT} "
            f"of {len(pairs)} extracted followers"
        )
        random.shuffle(pairs)
        pairs = pairs[:FOLLOWERS_MAX_PER_VISIT]

    # Filter via Gemini if configured. Same filter as discovery /
    # outreach commenter scrape — keeps behavior consistent.
    from config import DISCOVERY_FILTER_AMERICAN
    if DISCOVERY_FILTER_AMERICAN:
        handles = [p[0] for p in pairs]
        american = {h.lower() for h in filter_american_names(handles)}
        kept = [p for p in pairs if p[0].lower() in american]
        log.info(
            f"[{bot.username}]   American filter kept {len(kept)} of {len(pairs)}"
        )
        save_pairs = kept
    else:
        save_pairs = pairs

    bot.close_followers_modal()

    new = 0
    if save_pairs:
        new = db.add_scraped_users(bot.username, profile_url, save_pairs)
        db.log_action(
            bot.username, "scrape_followers", "ok",
            f"{new} new of {len(save_pairs)} kept ({len(pairs)} total)",
        )

    # Quick post-action checkpoint scan — IG sometimes throws an action
    # block right after a high-volume follower-list view.
    detect_any(bot, raise_on_match=True)

    # ── Phase 2: walk the profile's own posts and scrape commenters ──────
    # People who COMMENT on the creator are higher-intent than passive
    # followers, so we harvest them too. Gated by config so the operator
    # can disable it and only take the followers list.
    from config import SCRAPE_PROFILE_POSTS
    if SCRAPE_PROFILE_POSTS:
        try:
            new += scrape_profile_post_comments(
                bot, profile_url, stop_event=stop_event,
            )
        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(
                f"[{bot.username}] post-comment phase error on {profile_url}: {e}"
            )

    return new


def scrape_profile_post_comments(bot, profile_url: str, stop_event=None) -> int:
    """Walk the target profile's most-recent posts, open each, harvest the
    commenters, filter, persist. Human-paced — a wide inter-post gap and a
    bounded post count keep the visit looking like organic browsing rather
    than a scraper sweep.

    Returns the count of NEW scraped_users rows inserted across all posts.

    Assumes the followers modal (if any) is already closed. Re-navigates to
    the profile so the grid is on screen, collects permalinks, then visits
    each in turn. The profile is NOT marked scraped here — the caller
    (scrape_followers_at / run_scrape_target_profiles) owns that so both
    phases count as one "scrape" of the target.
    """
    from config import (
        SCRAPE_PROFILE_MAX_POSTS,
        SCRAPE_PROFILE_POST_GAP_MIN,
        SCRAPE_PROFILE_POST_GAP_MAX,
        DISCOVERY_FILTER_AMERICAN,
    )
    log = bot.log

    if stop_event is not None and stop_event.is_set():
        return 0

    # Make sure we're on the profile grid (the followers flow may have
    # left us mid-modal or the modal close may have shifted scroll).
    bot.go(profile_url)
    time.sleep(random.uniform(2.0, 3.5))

    post_urls = bot.get_profile_post_urls(max_count=SCRAPE_PROFILE_MAX_POSTS)
    if not post_urls:
        log.info(f"[{bot.username}]   No posts found on {profile_url} grid")
        return 0

    log.info(
        f"[{bot.username}]   Walking {len(post_urls)} post(s) from "
        f"{profile_url} for commenters"
    )

    total_new = 0
    for idx, post_url in enumerate(post_urls, 1):
        if stop_event is not None and stop_event.is_set():
            log.info(
                f"[{bot.username}]   Post-comment scrape stopped at "
                f"{idx-1}/{len(post_urls)}"
            )
            break

        try:
            bot.go(post_url)
            time.sleep(random.uniform(2.5, 4))

            # Expand the comment panel, then keep clicking "Load more
            # comments" (the + button) and scrolling until no new
            # commenters appear across several passes, we hit the per-post
            # cap, or the time budget runs out. This is what makes the
            # scraper actually drain the whole comment thread instead of
            # stopping after the first visible batch.
            _click_view_all_comments(bot)
            time.sleep(random.uniform(1.2, 2.5))

            deadline = time.time() + SCRAPE_TIMEOUT_SECONDS
            last_count = 0
            stall = 0
            while time.time() < deadline:
                if stop_event is not None and stop_event.is_set():
                    break
                current = len(_extract_commenters(bot))
                if current >= MAX_COMMENTS_PER_POST:
                    break
                if current == last_count:
                    stall += 1
                    # 4 passes with no growth → the "Load more" button is
                    # gone / thread exhausted.
                    if stall >= 4:
                        break
                else:
                    stall = 0
                last_count = current

                # Two loaders coexist depending on layout:
                #   - photo posts: a "Load more comments" + button
                #   - reels / modal: an infinite-scroll comment container
                # Click the button if present, AND always scroll the comment
                # PANEL (not the window) so the reel layout keeps loading.
                clicked = _load_more_comments(bot)
                _scroll_comments_panel(bot)
                time.sleep(random.uniform(1.3, 2.4) if clicked
                           else random.uniform(1.0, 1.8))

            pairs = _extract_commenters(bot)
            if not pairs:
                log.info(f"[{bot.username}]     [{idx}] no commenters on {post_url}")
            else:
                if DISCOVERY_FILTER_AMERICAN:
                    handles = [p[0] for p in pairs]
                    keep = {h.lower() for h in filter_american_names(handles)}
                    pairs = [p for p in pairs if p[0].lower() in keep]

                if pairs:
                    inserted = db.add_scraped_users(bot.username, post_url, pairs)
                    total_new += inserted
                    log.info(
                        f"[{bot.username}]     [{idx}/{len(post_urls)}] "
                        f"+{inserted} new commenters from {post_url}"
                    )

            # Post-action checkpoint scan — bail cleanly on action block.
            detect_any(bot, raise_on_match=True)

        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(f"[{bot.username}]     [{idx}] error on {post_url}: {e}")

        # Human-paced gap before the next post. stop_event.wait so a Stop
        # click interrupts the gap immediately.
        gap = random.uniform(SCRAPE_PROFILE_POST_GAP_MIN, SCRAPE_PROFILE_POST_GAP_MAX)
        if stop_event is not None:
            if stop_event.wait(gap):
                break
        else:
            time.sleep(gap)

    log.info(
        f"[{bot.username}]   Post-comment scrape done: +{total_new} new across "
        f"{len(post_urls)} post(s)"
    )
    return total_new
