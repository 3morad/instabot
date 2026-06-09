"""
Target post scraping — replaces the Threads bot's mother-post repost task.

Per-account, the user supplies a list of Instagram post URLs (typically
competitor or niche posts with engaged audiences). At its scheduled cadence
the worker calls run_scrape_targets(bot), which:

  1. Picks the least-recently-scraped post from target_posts (by username)
  2. Opens it
  3. Clicks "View all N comments" / loads more until we have a healthy sample
  4. Extracts (commenter_username, display_name) pairs from the comments DOM
  5. Inserts them into scraped_users (UNIQUE constraint dedups)
  6. Stamps target_posts.last_scraped_at + scrape_count

The mass-follow runner in tasks/engagement.py later consumes these rows when
the user clicks "Run Mass Follow" in the Target Posts tab.

Daily caps: scraping is treated as "browsing" (read-only navigation + scrolling).
We do NOT log scraping under any of the five capped action types — but the
worker still respects sleep windows and cooldowns before invoking this task,
so the account isn't burning hours of activity time during its rest window.
"""
import json
import random
import time

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

import data.db as db
from tasks.checkpoints import detect_any


# How many comments we try to load per post. IG truncates the initial comment
# panel; we click "View all N comments" / "Load more" until we hit this many
# or the panel won't load any more. Kept modest so a single scrape session
# doesn't burn 10+ minutes per post.
MAX_COMMENTS_PER_POST = 80

# Time budget per post — bail if we're still expanding past this.
SCRAPE_TIMEOUT_SECONDS = 180


def run_scrape_targets(bot, max_posts: int = 1) -> int:
    """Scrape commenters from up to max_posts target URLs.

    Picks the least-recently-scraped target each iteration so a long list
    cycles fairly. Returns total NEW commenters inserted across all posts.

    Defaults to max_posts=1 — the worker calls this once per active loop tick,
    cadence is set there (every 4-8h randomized).
    """
    log = bot.log
    total_new = 0

    for _ in range(max_posts):
        target = db.get_least_recently_scraped_target(bot.username)
        if not target:
            log.info(f"[{bot.username}] No target posts configured — skipping scrape")
            return total_new

        post_url = target["post_url"]
        log.info(f"[{bot.username}] Scraping commenters from: {post_url}")

        try:
            new_count = _scrape_one_post(bot, post_url)
            db.mark_target_scraped(target["id"])
            db.log_action(
                bot.username, "scrape_targets", "ok",
                f"{new_count} new from {post_url}"
            )
            log.info(f"[{bot.username}] Scrape done: +{new_count} new commenters")
            total_new += new_count
        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                # Bail completely — worker will catch and exit.
                raise
            log.warning(f"[{bot.username}] Scrape error on {post_url}: {e}")
            db.log_action(bot.username, "scrape_targets", "failed", str(e))

        # Brief gap between posts if max_posts > 1
        time.sleep(random.uniform(15, 30))

    return total_new


def _scrape_one_post(bot, post_url: str) -> int:
    """Open post → expand comments → harvest usernames → write to DB."""
    bot.go(post_url)
    time.sleep(random.uniform(2.5, 4))

    # Some posts hide comments behind "View all N comments" — click if visible
    _click_view_all_comments(bot)
    time.sleep(random.uniform(1.5, 3))

    # Repeatedly click "Load more comments" (the + button or text link) and
    # scroll the panel until we hit the cap or the time budget.
    deadline = time.time() + SCRAPE_TIMEOUT_SECONDS
    last_count = 0
    stall_passes = 0

    while time.time() < deadline:
        users = _extract_commenters(bot)
        bot.log.debug(f"[{bot.username}] Comments visible: {len(users)}")

        if len(users) >= MAX_COMMENTS_PER_POST:
            break
        if len(users) == last_count:
            stall_passes += 1
            if stall_passes >= 3:
                break  # nothing new is loading; we've reached the bottom
        else:
            stall_passes = 0
        last_count = len(users)

        # Try to load more. Two patterns: a dedicated button, or scrolling
        # the comments dialog/section to trigger lazy-load.
        loaded = _load_more_comments(bot)
        if not loaded:
            # Scroll the page (or the comments dialog) and wait
            bot.driver.execute_script("window.scrollBy(0, 600);")
            time.sleep(random.uniform(1, 2))

    users = _extract_commenters(bot)
    if not users:
        bot.log.warning(f"[{bot.username}] No commenters extracted from {post_url}")
        return 0

    inserted = db.add_scraped_users(bot.username, post_url, users)
    bot.log.info(
        f"[{bot.username}] Extracted {len(users)} commenters, "
        f"{inserted} new (rest were dupes)"
    )

    # Quick checkpoint scan after the scraping session — heavy DOM activity
    # can occasionally trigger an action block.
    detect_any(bot, raise_on_match=True)

    return inserted


def _click_view_all_comments(bot):
    """If the post page shows 'View all N comments', click it to open the
    full comment dialog. No-op if the panel is already expanded."""
    for xpath in [
        '//span[contains(text(),"View all") and contains(text(),"comments")]',
        '//span[contains(text(),"View") and contains(text(),"comment")]',
        '//*[@role="button" and contains(., "View all")]',
    ]:
        try:
            el = WebDriverWait(bot.driver, 3).until(
                EC.element_to_be_clickable((By.XPATH, xpath))
            )
            bot.smart_click(el)
            return True
        except Exception:
            continue
    return False


def _load_more_comments(bot) -> bool:
    """Click the load-more button (+ icon) or the literal 'Load more comments'
    text. Returns True if a click succeeded."""
    try:
        clicked = bot.driver.execute_script("""
            // The + button has aria-label="Load more comments" (it's an
            // <svg aria-label="Load more comments"> inside a <button>).
            // Scroll it into view first — IG only mounts the button at the
            // bottom of the currently-loaded comments, and a click on an
            // off-screen element silently no-ops.
            const labelMatches = document.querySelectorAll('[aria-label]');
            for (const el of labelMatches) {
                const lbl = (el.getAttribute('aria-label') || '').toLowerCase();
                if (lbl.includes('load more comments')) {
                    const target = el.closest('button, [role="button"]') || el;
                    target.scrollIntoView({block: 'center'});
                    target.click();
                    return 'aria-label';
                }
            }
            // Fallback: text-based load-more
            const buttons = document.querySelectorAll('button, [role="button"]');
            for (const b of buttons) {
                const t = (b.innerText || b.textContent || '').toLowerCase();
                if (t.includes('load more') || t === 'view more comments') {
                    b.scrollIntoView({block: 'center'});
                    b.click();
                    return 'text';
                }
            }
            return null;
        """)
        if clicked:
            time.sleep(random.uniform(1.5, 2.8))
            return True
    except Exception:
        pass
    return False


def _scroll_comments_panel(bot) -> bool:
    """Scroll the comments container (NOT the page) to trigger lazy-load.

    On photo posts the comments load behind a "Load more comments" button,
    but on reels (and the newer modal layout) the comment list lives in its
    own scrollable inner <div> with infinite scroll — there's no button, and
    a window scroll does nothing because the page itself doesn't move.

    We locate the scrollable container by finding a comment entry (their
    timestamp links contain "/c/") and walking up to the nearest ancestor
    that actually has scroll room with overflow-y auto/scroll, then pin its
    scrollTop to the bottom. Falls back to a div-scan, then to window scroll.

    Returns True if a dedicated comment container was scrolled.
    """
    try:
        return bool(bot.driver.execute_script(r"""
            // Style-only test: a container is "scrollable" if its overflow-y
            // is auto/scroll, REGARDLESS of whether it currently overflows.
            // (When only a few comments are loaded the panel hasn't grown
            // past its height yet — but it's still the right element to
            // scroll, and doing so triggers the next lazy-load batch.)
            function styledScrollable(el) {
                if (!el || el.nodeType !== 1) return false;
                const s = window.getComputedStyle(el);
                return s.overflowY === 'auto' || s.overflowY === 'scroll'
                    || s.overflow === 'auto' || s.overflow === 'scroll';
            }

            const anchors = document.querySelectorAll('a[href*="/c/"]');
            if (!anchors.length) return false;  // no comments mounted yet

            // 1. Walk up from the FIRST comment to the nearest ancestor that
            //    is style-scrollable. This is the reel / modal panel.
            let node = anchors[0].parentElement;
            for (let i = 0; i < 15 && node && node !== document.body; i++) {
                if (styledScrollable(node)) {
                    node.scrollTop = node.scrollHeight;
                    // Nudge with a wheel event too — some IG builds gate
                    // lazy-load on the wheel handler, not scrollTop alone.
                    node.dispatchEvent(new WheelEvent('wheel',
                        {deltaY: 800, bubbles: true}));
                    return true;
                }
                node = node.parentElement;
            }

            // 2. No style-scrollable ancestor → comments are in the normal
            //    page flow (classic photo-post layout). Bring the LAST
            //    comment into view, which scrolls whatever actually holds
            //    it. We deliberately do NOT call window.scrollBy with a big
            //    delta here — on a reel that would jump to the next reel.
            anchors[anchors.length - 1].scrollIntoView(
                {block: 'end', inline: 'nearest'});
            return true;
        """))
    except Exception:
        return False


def _extract_commenters(bot) -> list:
    """Scrape the visible comment list. Returns list of (username, display_name)
    tuples, deduplicated within this scrape pass.

    Anchored on IG's real comment structure (confirmed from live DOM):
      <ul class="_a9ym">                  ← each top-level comment thread
        <li class="_a9zj _a9zl">
          <h3>                             ← name header (ONLY used for commenters)
            <a href="/{handle}/">{handle}</a>
          </h3>
          <div class="xt0psk2">
            <span class="_ap3a ...">{comment text}</span>
          </div>
        </li>
      </ul>
      <ul class="_a9yo">                  ← reply thread (optional)
        ... same shape ...
      </ul>

    Strategy: query every <h3> on the page that contains an <a> with a
    single-segment href like "/handle/". That selector is the most stable
    hook IG gives us — <h3> is reserved for commenter name headers
    everywhere on the post page; the post body itself uses <span> for the
    caption, never <h3>. So we don't accidentally pick up the post author.

    Falls back to the older `ul._a9ym` class hook if <h3> doesn't yield
    results (in case IG ever changes the DOM tag).
    """
    js = r"""
    function getCommenters() {
        // Reserved IG paths — never treat these as commenter handles
        const PROTECTED = new Set([
            'explore','reels','direct','accounts','about','privacy','terms',
            'p','tv','stories','locations','legal','press','jobs','help',
            'developer','api','web','contact','blog','tags','hashtag'
        ]);
        const RE = /^\/([A-Za-z0-9._]{2,30})\/?$/;

        const results = [];
        const seen = new Set();

        // Inner: process one anchor, push (handle, display_name) if it's a
        // valid commenter we haven't seen yet. No-op for nav/UI links.
        function harvest(anchor) {
            const href = anchor.getAttribute('href') || '';
            const m = href.match(RE);
            if (!m) return;
            const uname = m[1].toLowerCase();
            if (PROTECTED.has(uname)) return;
            if (seen.has(uname)) return;

            // On IG comments the link text IS the handle. We still grab it
            // separately so the (username, display_name) tuple structure
            // stays correct if IG ever surfaces a separate display name.
            let display = (anchor.innerText || anchor.textContent || '').trim();
            display = display.split('\n')[0].slice(0, 80) || uname;

            seen.add(uname);
            results.push([uname, display]);
        }

        // ── Primary anchor: <h3> > <a href="/handle/"> ────────────────
        // IG uses <h3> only for commenter name headers. The post itself
        // doesn't put its author in an <h3>, so we don't pick up the
        // owner of the post here — exactly what we want.
        const h3Anchors = document.querySelectorAll('h3 a[href^="/"]');
        for (const a of h3Anchors) harvest(a);

        // ── Secondary anchor: ul._a9ym structural fallback ────────────
        // If the <h3> selector returned nothing (IG ships a tag change),
        // fall back to the comment <ul> classes. _a9ym is the per-thread
        // wrapper observed in live DOM; _a9yo is the replies wrapper.
        if (results.length === 0) {
            const commentLists = document.querySelectorAll(
                'ul._a9ym a[href^="/"], ul._a9yo a[href^="/"]'
            );
            for (const a of commentLists) harvest(a);
        }

        // ── Tertiary: reel / modal layout ─────────────────────────────
        // Reels (and the newer modal) render comments WITHOUT <h3> or
        // ul._a9ym. The commenter's username link wraps a
        // <span class="_ap3a ...">handle</span>. The avatar link to the
        // SAME handle wraps an <img> (no _ap3a span), and the comment-text
        // span also uses _ap3a but is NOT inside a profile <a> — so
        // "profile anchors that contain a span._ap3a" isolates exactly the
        // commenter username links.
        if (results.length === 0) {
            for (const a of document.querySelectorAll('a[href^="/"]')) {
                if (a.querySelector('span._ap3a')) harvest(a);
            }
        }

        // ── Final fallback: pair each "/c/" comment-timestamp link with
        // the nearest commenter handle link in its comment row. Used only
        // if the class-based selector above changes out from under us.
        if (results.length === 0) {
            const cAnchors = document.querySelectorAll('a[href*="/c/"]');
            for (const c of cAnchors) {
                let row = c.parentElement;
                for (let i = 0; i < 8 && row && row !== document.body; i++) {
                    let found = null;
                    for (const a of row.querySelectorAll('a[href^="/"]')) {
                        const href = (a.getAttribute('href') || '').split('?')[0];
                        const m = href.match(RE);
                        if (m && !PROTECTED.has(m[1].toLowerCase())) { found = a; break; }
                    }
                    if (found) { harvest(found); break; }
                    row = row.parentElement;
                }
            }
        }

        return JSON.stringify(results);
    }
    return getCommenters();
    """
    try:
        raw = bot.driver.execute_script(js)
        pairs = json.loads(raw)
        return [(uname, display) for uname, display in pairs if uname]
    except Exception as e:
        bot.log.warning(f"[{bot.username}] Comment scrape JS failed: {e}")
        return []
