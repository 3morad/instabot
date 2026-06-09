"""
Discovery mode — read-only feed browsing + commenter scraping.

Behavior:
  - Open home feed
  - Scroll SLOWLY (small steps, long dwells) — looks like a real person
    leisurely scrolling, not a script chewing through the feed
  - At a configurable rate per scroll tick, pick a visible post and open
    it AS A MODAL OVERLAY (not a full navigation) — IG keeps the home
    feed mounted behind the modal, so we don't lose scroll position
  - In the modal: scroll the comment panel + click "Load more comments"
    until we have a healthy sample (or the panel won't load more)
  - Scrape commenters (h3-anchored), optionally Gemini-filter for
    American-likely handles, persist to scraped_users
  - Press Escape to close the modal — back to the same feed scroll
    position, continue scrolling

This mode performs zero capped actions (no likes, follows, comments,
posts). It exists to build the scraped_users pool that the Target Posts
tab consumes for mass-follow.

Exit conditions:
  - Sleep window onsets (handled by run_discovery_loop)
  - Cooldown set by a checkpoint scan (CheckpointDetected propagates)
  - Browser session dies (re-raised so worker catches and respawns)
"""
from __future__ import annotations

import random
import time

from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains

import data.db as db
from config import (
    DISCOVERY_MAX_POSTS_PER_SESSION,
    DISCOVERY_SESSION_SECONDS,
    DISCOVERY_SCRAPE_CHANCE,
    DISCOVERY_REST_MIN_MINUTES,
    DISCOVERY_REST_MAX_MINUTES,
    DISCOVERY_FILTER_AMERICAN,
    DISCOVERY_SCROLL_MIN_PX,
    DISCOVERY_SCROLL_MAX_PX,
    DISCOVERY_GAP_MIN_S,
    DISCOVERY_GAP_MAX_S,
    DISCOVERY_READ_CHANCE,
    DISCOVERY_READ_MIN_S,
    DISCOVERY_READ_MAX_S,
    DISCOVERY_COMMENT_LOAD_PASSES,
)
from tasks.target_posts import _extract_commenters
from tasks.engagement import filter_american_names


# ─────────────────────────────────────────────────────────────────────────────
# Outer loop — drives sessions back-to-back with rest periods
# ─────────────────────────────────────────────────────────────────────────────

def run_discovery_loop(bot, username: str, log) -> None:
    """Run discovery sessions with rest periods between. Returns only on
    sleep window onset, cooldown, or fatal exception (which the worker
    catches)."""
    log.info(
        f"[{username}] Discovery loop entered "
        f"(session={DISCOVERY_SESSION_SECONDS}s, "
        f"max posts/session={DISCOVERY_MAX_POSTS_PER_SESSION}, "
        f"scroll {DISCOVERY_SCROLL_MIN_PX}-{DISCOVERY_SCROLL_MAX_PX}px, "
        f"american_filter={DISCOVERY_FILTER_AMERICAN})"
    )

    session = 0
    while True:
        if db.is_in_sleep_window(username):
            log.info(f"[{username}] Sleep window reached — exiting discovery loop")
            return
        if db.is_in_cooldown(username):
            log.info(f"[{username}] Cooldown active — exiting discovery loop")
            return

        session += 1
        log.info(f"[{username}] ── Discovery session #{session} ──")
        new_total = run_discovery_session(bot)
        log.info(
            f"[{username}] Session #{session} done — "
            f"+{new_total} new commenters in pool"
        )

        # Rest in 10s chunks so we can bail fast on sleep/cooldown onset.
        rest_min = random.randint(
            DISCOVERY_REST_MIN_MINUTES, DISCOVERY_REST_MAX_MINUTES
        )
        log.info(f"[{username}] Rest {rest_min} min before next session")
        for _ in range(rest_min * 6):
            time.sleep(10)
            if db.is_in_sleep_window(username) or db.is_in_cooldown(username):
                log.info(f"[{username}] Sleep/cooldown during rest — exiting")
                return


# ─────────────────────────────────────────────────────────────────────────────
# One session — slow feed browse with periodic comment scrapes via modal
# ─────────────────────────────────────────────────────────────────────────────

def run_discovery_session(bot) -> int:
    """Browse the feed for DISCOVERY_SESSION_SECONDS, opening a fraction
    of visible posts in the IG modal overlay to scrape their comments.
    Returns total NEW commenters added (dedup'd by DB UNIQUE constraint)."""
    log = bot.log

    try:
        bot.go_home()
    except Exception as e:
        from core.bot import CheckpointDetected
        if isinstance(e, CheckpointDetected):
            raise
        log.warning(f"[{bot.username}] discovery go_home failed: {e}")
        return 0

    # Initial settle — let the feed render before we start scrolling
    time.sleep(random.uniform(3.0, 5.0))

    seen_urls: set[str] = set()
    scanned = 0
    new_total = 0
    end_time = time.time() + DISCOVERY_SESSION_SECONDS

    while time.time() < end_time and scanned < DISCOVERY_MAX_POSTS_PER_SESSION:
        # ── Small scroll on the home feed ──────────────────────────────
        # We scroll a screen-fraction at a time so several posts come
        # into view, then dwell — mimics reading-while-scrolling.
        try:
            scroll_px = random.randint(
                DISCOVERY_SCROLL_MIN_PX, DISCOVERY_SCROLL_MAX_PX
            )
            bot.driver.execute_script(f"window.scrollBy(0, {scroll_px});")
        except Exception as e:
            err = str(e)
            if any(k in err for k in (
                "invalid session id", "not connected to DevTools",
                "no such window",
            )):
                raise
            time.sleep(2)
            continue

        # ── Long dwell ─────────────────────────────────────────────────
        # Two modes: "read" (long, 5-18s) for ~55% of ticks; "gap" (short,
        # 3-8s) for the rest. Average dwell is ~7-10s per scroll, which
        # is what a human casually browsing actually does.
        if random.random() < DISCOVERY_READ_CHANCE:
            time.sleep(random.uniform(DISCOVERY_READ_MIN_S, DISCOVERY_READ_MAX_S))
        else:
            time.sleep(random.uniform(DISCOVERY_GAP_MIN_S, DISCOVERY_GAP_MAX_S))

        # ── Maybe scrape this post (rolling chance per scroll tick) ────
        if random.random() >= DISCOVERY_SCRAPE_CHANCE:
            continue

        # Open the topmost visible post AS A MODAL — does NOT navigate
        # away from the home feed (URL changes to /p/SHORTCODE/ but the
        # feed stays mounted behind the modal in IG's SPA).
        post_url = _open_visible_post_modal(bot)
        if not post_url:
            continue

        if post_url in seen_urls:
            # Same post we already scanned this session — close and skip
            _close_post_modal(bot)
            time.sleep(random.uniform(1.5, 3.0))
            continue
        seen_urls.add(post_url)

        try:
            new = _scrape_open_modal(bot, post_url)
        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(f"[{bot.username}] scrape error on {post_url}: {e}")
            new = 0

        new_total += new
        scanned += 1
        log.info(
            f"[{bot.username}]   Scan {scanned}/{DISCOVERY_MAX_POSTS_PER_SESSION}: "
            f"+{new} new from {post_url}"
        )

        # Close the modal with Escape — IG returns us to the feed at
        # exactly the scroll position we were at when we opened it.
        _close_post_modal(bot)
        # Small pause + slight scroll so we don't immediately re-trigger
        # on the same post that's still topmost.
        time.sleep(random.uniform(2.0, 4.0))
        try:
            bot.driver.execute_script(
                f"window.scrollBy(0, {random.randint(200, 400)});"
            )
        except Exception:
            pass

    log.info(
        f"[{bot.username}] Session ended — "
        f"scanned {scanned} posts, {new_total} new commenters total"
    )
    return new_total


# ─────────────────────────────────────────────────────────────────────────────
# Modal open / close
# ─────────────────────────────────────────────────────────────────────────────

def _open_visible_post_modal(bot) -> str | None:
    """Click a visible feed post to open the IG post-detail modal.

    Strategy:
      1. Find the topmost <article> at least partially in viewport
      2. Pick its permalink (<a href="/p/SHORTCODE/">) — we use this as
         the post URL for logging and DB storage
      3. Click the comment SVG inside that article (opens the modal AND
         focuses the comment panel) — falls back to clicking the
         permalink anchor itself if the SVG isn't found
      4. Fire a full pointer/mouse event sequence (not just .click() —
         IG's React handlers respect the pointer phase)

    Returns the absolute post URL once the modal click has been issued,
    or None if no scrapeable post was visible. The caller is responsible
    for waiting + verifying the modal mounted.

    IMPORTANT: this does NOT call driver.get(). Using driver.get() would
    do a full page navigation, dropping the feed scroll position and
    triggering IG's "loading…" splash. The modal click stays inside the
    SPA — the address bar updates via pushState but the feed remains
    mounted behind the modal.
    """
    try:
        result = bot.driver.execute_script(r"""
            function fireClick(el) {
                const r = el.getBoundingClientRect();
                const x = r.left + r.width / 2;
                const y = r.top + r.height / 2;
                for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) {
                    el.dispatchEvent(new MouseEvent(t, {
                        bubbles: true, cancelable: true, view: window,
                        clientX: x, clientY: y, button: 0,
                    }));
                }
            }
            const PERM_RE = /^\/p\/([A-Za-z0-9_-]+)\/?$/;

            const articles = document.querySelectorAll('article');
            for (const art of articles) {
                const r = art.getBoundingClientRect();
                // At least partially in viewport — header band visible
                if (r.bottom < 200) continue;
                if (r.top > window.innerHeight - 100) continue;

                // Find this article's permalink (for the return value)
                let href = null;
                const links = art.querySelectorAll('a[href*="/p/"]');
                for (const a of links) {
                    const h = (a.getAttribute('href') || '').split('?')[0];
                    if (PERM_RE.test(h)) { href = h; break; }
                }
                if (!href) continue;

                // Prefer clicking the comment SVG — opens modal AND
                // focuses the comment area, which usually causes IG to
                // pre-mount the comment list.
                const commentSvg = art.querySelector('svg[aria-label="Comment"]');
                if (commentSvg) {
                    let el = commentSvg;
                    for (let i = 0; i < 8 && el; i++) {
                        if (el.getAttribute && (
                                el.getAttribute('role') === 'button' ||
                                el.tagName === 'BUTTON')) break;
                        el = el.parentElement;
                    }
                    fireClick(el || commentSvg);
                    return href;
                }

                // Fallback: click the timestamp anchor (its <a> wraps a
                // <time>) — also opens the modal, just doesn't auto-
                // scroll to comments.
                const tsAnchor = Array.from(links).find(a => a.querySelector('time'));
                if (tsAnchor) {
                    fireClick(tsAnchor);
                    return href;
                }

                // Last-resort fallback: click the first permalink anchor
                fireClick(links[0]);
                return href;
            }
            return null;
        """)
        if not result:
            return None

        # Wait for the modal to mount. IG's modal animates in over
        # ~250-400ms; comments need another tick to lazy-load. We pause
        # 2-4s before the caller scrapes.
        time.sleep(random.uniform(2.5, 4.0))

        if result.startswith("/"):
            return f"{bot.BASE_URL}{result}"
        return result
    except Exception as e:
        bot.log.debug(f"[{bot.username}] _open_visible_post_modal: {e}")
        return None


def _close_post_modal(bot) -> None:
    """Press Escape to close the IG post-detail modal. Returns the feed
    to its previous scroll position (IG handles this in the SPA — we
    don't reload anything). No-op if no modal is open."""
    try:
        ActionChains(bot.driver).send_keys(Keys.ESCAPE).perform()
    except Exception:
        pass
    time.sleep(random.uniform(0.8, 1.6))


# ─────────────────────────────────────────────────────────────────────────────
# Comment-panel loading (scroll + click "Load more comments")
# ─────────────────────────────────────────────────────────────────────────────

def _ensure_comments_loaded(bot, passes: int) -> int:
    """Coax IG into rendering more comments inside the open modal.

    On each pass:
      1. Find the comment <ul> (or its scrollable ancestor) and scroll it
         to the bottom — triggers IG's lazy-load
      2. Click any "Load more comments" + button (aria-label match)
      3. Wait for the new comments to mount

    Returns the count of <h3 a> comment headers visible at the end —
    callers can use this to log and to retry with more passes if the
    count is suspiciously low.

    Why scroll the panel rather than the window: the modal's comment
    list lives inside an overflow:auto container. window.scrollBy on
    /p/SHORTCODE/ scrolls the page underneath the modal (which we don't
    care about); the comments only load when their own container is
    scrolled.
    """
    visible_after = 0
    for i in range(passes):
        try:
            # Step 1: scroll the comment-list ancestor with overflow scroll.
            # We try common IG class hooks (_a9z6 etc, _a9ym is per-thread)
            # then fall back to walking up from any <h3> in the modal.
            bot.driver.execute_script(r"""
                function scrollCommentList() {
                    // Try class-based hook first
                    let list = document.querySelector(
                        'ul._a9z6, ul._a9z9, ul._a9za, ul._a9ym'
                    );
                    // Fallback: any <h3> with a profile anchor implies we're
                    // looking at a comment row; walk up to a ul.
                    if (!list) {
                        const h3 = document.querySelector('h3 a[href^="/"]');
                        if (h3) list = h3.closest('ul');
                    }
                    if (!list) return 'no-list';

                    // Walk up until we find a scrollable ancestor
                    let el = list;
                    for (let i = 0; i < 12 && el && el !== document.body; i++) {
                        const s = window.getComputedStyle(el);
                        if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
                                && el.scrollHeight > el.clientHeight) {
                            el.scrollTop = el.scrollHeight;
                            return 'scrolled-ancestor';
                        }
                        el = el.parentElement;
                    }
                    // Last resort: scroll the list itself
                    list.scrollTop = list.scrollHeight;
                    return 'scrolled-list';
                }
                return scrollCommentList();
            """)
            time.sleep(random.uniform(1.2, 2.2))

            # Step 2: click any visible "Load more comments" + button.
            # aria-label is the most reliable hook — text varies by locale.
            bot.driver.execute_script(r"""
                const svgs = document.querySelectorAll(
                    'svg[aria-label="Load more comments"]'
                );
                for (const svg of svgs) {
                    const btn = svg.closest('button, [role="button"]')
                              || svg.parentElement;
                    if (btn) btn.click();
                }
            """)
            time.sleep(random.uniform(1.5, 2.8))

            # Step 3: count what's visible now. If it's the same as last
            # pass (no new content loaded), break early — the panel is
            # exhausted, no point burning more passes.
            current = bot.driver.execute_script(
                'return document.querySelectorAll(\'h3 a[href^="/"]\').length;'
            ) or 0
            if current == visible_after and i > 0:
                # No new commenters loaded — bail
                break
            visible_after = current
        except Exception:
            time.sleep(1)

    return visible_after


# ─────────────────────────────────────────────────────────────────────────────
# Scrape the currently-open modal
# ─────────────────────────────────────────────────────────────────────────────

def _scrape_open_modal(bot, post_url: str) -> int:
    """Scrape commenters from the currently-open IG post modal. Returns
    new commenter rows added to scraped_users.

    Two-pass retry: if the first scrape returns zero (likely because the
    comment panel hadn't fully rendered yet), wait + scroll-load more,
    then try again before giving up.
    """
    log = bot.log

    # Load comments before reading the DOM. This is the step that was
    # missing — without it, the panel might only have 0-3 comments
    # mounted when we read, hence the "0 commenters found" reports.
    visible = _ensure_comments_loaded(bot, passes=DISCOVERY_COMMENT_LOAD_PASSES)
    log.debug(
        f"[{bot.username}]   Comment headers visible after load passes: {visible}"
    )

    pairs = _extract_commenters(bot)

    # Retry once if empty — sometimes the panel needs more time
    if not pairs:
        log.info(
            f"[{bot.username}]   First scrape empty, retrying with longer load"
        )
        time.sleep(random.uniform(2.0, 3.5))
        _ensure_comments_loaded(bot, passes=2)
        pairs = _extract_commenters(bot)

    if not pairs:
        log.info(
            f"[{bot.username}]   No commenters found on {post_url} "
            f"(panel may have been gated by IG, or post has no comments)"
        )
        return 0

    log.info(f"[{bot.username}]   Found {len(pairs)} commenters")

    if DISCOVERY_FILTER_AMERICAN:
        handles = [p[0] for p in pairs]
        american_set = {h.lower() for h in filter_american_names(handles)}
        kept = [p for p in pairs if p[0].lower() in american_set]
        log.info(
            f"[{bot.username}]   American filter kept {len(kept)} of {len(pairs)}"
        )
        save_pairs = kept
    else:
        save_pairs = pairs

    if not save_pairs:
        return 0

    new = db.add_scraped_users(bot.username, post_url, save_pairs)
    db.log_action(
        bot.username, "discovery_scrape", "ok",
        f"{new} new of {len(save_pairs)} kept ({len(pairs)} total commenters)",
    )
    return new
