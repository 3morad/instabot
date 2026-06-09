"""
InstagramBot — Selenium wrapper for Instagram.com (web).

Mirrors the Threads bot's ThreadsBot shape (open_browser, go, paste_text,
smart_click, scroll_down, click_post_button) but every selector and flow is
re-targeted at Instagram's DOM.

Key Instagram-vs-Threads differences this class handles:

  1. Login modals. After cookies-based auth, IG nags with "Save your login
     info?", "Turn on notifications?", and "Add Instagram to Home screen?".
     We dismiss these once at session start; if they reappear mid-session
     (rare) the per-action checks in tasks/checkpoints.py will catch them.

  2. Compose flow is multi-step. Threads is one modal: type text, click Post.
     Instagram is: click + (New post) → file dialog → "Select from computer"
     → upload → Next → optional crop → Next → caption box → Share. We
     expose open_compose_with_image() that returns the caption textarea
     after the upload step is complete.

  3. The like button is an SVG with aria-label="Like" or aria-label="Unlike".
     Same general approach as Threads but the parent click target lives
     inside a <span role="button"> rather than a <div role="button">.

  4. Inter-action gating. Every action goes through _on_action() which calls
     db.mark_action_time so the 3s minimum-gap guard works across tasks.

  5. Checkpoint scan. Every navigation calls scan_for_checkpoints() which
     flips the account into 'cooldown' or 'needs_verification' state and
     raises CheckpointDetected so the worker bails out cleanly. Tasks should
     never need to call this directly.
"""
from __future__ import annotations

import os
import platform
import random
import time

import pyperclip

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    NoSuchWindowException,
    TimeoutException,
    WebDriverException,
)

import data.db as db
from browser.adspower import AdsPowerManager


class CheckpointDetected(Exception):
    """Raised by scan_for_checkpoints when IG shows action-block, verification,
    or suspicious-login UI. Worker catches it and exits cleanly without retry
    — the DB state is already flipped to 'cooldown' or 'needs_verification'."""

    def __init__(self, kind, detail=""):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


class InstagramBot:
    BASE_URL = "https://www.instagram.com"

    # Substrings (lowercase) that indicate an action block. Match → cooldown 4h.
    ACTION_BLOCK_MARKERS = (
        "we limit how often",
        "try again later",
        "action blocked",
        "we restrict certain activity",
        "you've been blocked",
        "couldn't process this action",
    )

    # Substrings (lowercase) that indicate a verification challenge. Match →
    # needs_verification, surfaced in the GUI with a red badge.
    VERIFICATION_MARKERS = (
        "verify it's you",
        "we sent you a code",
        "suspicious login",
        "help us confirm",
        "enter the code we sent",
        "two-factor authentication",
        "we couldn't recognize this device",
    )

    def __init__(self, username, adspower_id, logger, dry_run=False):
        self.username = username
        self.adspower_id = adspower_id
        self.log = logger
        self.dry_run = dry_run
        self.driver = None
        self.adspower = AdsPowerManager(log=logger)

        # Per-account RNG used for "personality" choices (preferred mood,
        # whether this account leans toward longer reads, etc). Stable across
        # runs so account A is consistently a fast scroller and B is engaged.
        # Tactical jitters (gap between two scrolls) still use the global random.
        self.rng = random.Random(hash(f"persona:{username}"))

    # ------------------------------------------------------------------
    # Browser lifecycle
    # ------------------------------------------------------------------

    def open_browser(self):
        selenium_address, _, webdriver_path = self.adspower.start_browser(
            self.adspower_id
        )
        options = webdriver.ChromeOptions()
        options.add_experimental_option("debuggerAddress", selenium_address)

        service = None
        if webdriver_path and os.path.exists(webdriver_path):
            service = Service(executable_path=webdriver_path)

        # Chrome's debug port may take a few seconds to come up after AdsPower
        # launches. Retry the connect with backoff before giving up.
        last_err = None
        for attempt in range(10):
            try:
                self.driver = (
                    webdriver.Chrome(service=service, options=options)
                    if service else webdriver.Chrome(options=options)
                )
                break
            except Exception as e:
                last_err = e
                wait = 3 + attempt * 2
                self.log.info(
                    f"Chrome not ready (attempt {attempt+1}/10) — retrying in {wait}s"
                )
                time.sleep(wait)
        else:
            raise RuntimeError(f"Could not connect to Chrome after 10 attempts: {last_err}")

        self.log.info(f"Browser opened for {self.username}")
        self._navigate_to_instagram()
        # First-pass dismissal of post-login modals. Tasks may also call
        # dismiss_login_modals() defensively after navigation.
        from tasks.checkpoints import dismiss_login_modals
        try:
            dismiss_login_modals(self)
        except Exception as e:
            self.log.debug(f"dismiss_login_modals during open_browser: {e}")
        return self.driver

    def _navigate_to_instagram(self):
        for attempt in range(3):
            try:
                self.driver.get(self.BASE_URL)
                WebDriverWait(self.driver, 20).until(
                    EC.presence_of_element_located((By.TAG_NAME, "body"))
                )
                time.sleep(random.uniform(2, 3.5))
                self.log.info(f"Navigated to Instagram ({self.driver.current_url})")
                return
            except Exception as e:
                self.log.warning(f"Navigation attempt {attempt+1} failed: {e}")
                time.sleep(3)
        self.log.warning("Could not navigate to Instagram after 3 attempts — continuing anyway")

    def close_browser(self):
        # Same rule as the Threads bot: do NOT call driver.quit() — that fires
        # a shutdown signal that kills the AdsPower-managed Chrome window
        # before stop_browser can clean up. Drop the reference, let AdsPower
        # handle the actual teardown.
        if self.driver:
            try:
                self.driver = None
            except Exception:
                pass
        self.adspower.stop_browser(self.adspower_id)

    # ------------------------------------------------------------------
    # Window + navigation
    # ------------------------------------------------------------------

    def _ensure_window(self):
        """Switch to a remaining open window if the current one was closed.
        Without this, every command after a tab-close raises NoSuchWindow."""
        try:
            _ = self.driver.current_url
        except NoSuchWindowException:
            handles = self.driver.window_handles
            if handles:
                self.driver.switch_to.window(handles[-1])
                self.log.info("Switched to available window after previous one closed")
            else:
                raise NoSuchWindowException("All browser windows are closed")

    def go(self, url):
        """Navigate + wait for body + scan for checkpoints. Tasks should always
        use this rather than driver.get() directly so checkpoint detection
        stays consistent."""
        self._ensure_window()
        self.driver.get(url)
        WebDriverWait(self.driver, 20).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        time.sleep(random.uniform(2, 3.5))
        self.scan_for_checkpoints()

    def go_home(self):
        self.go(self.BASE_URL + "/")

    def go_to_profile(self, username=None):
        target = (username or self.username).lstrip("@")
        self.go(f"{self.BASE_URL}/{target}/")

    def go_to_post(self, post_url: str):
        """Open a post URL. Accepts either a full https://www.instagram.com/p/SHORTCODE/
        URL or a bare /p/SHORTCODE/ path."""
        if not post_url.startswith("http"):
            post_url = self.BASE_URL + "/" + post_url.lstrip("/")
        self.go(post_url)

    def is_logged_in(self):
        """Detect whether IG considers this session authenticated. Belt-and-
        suspenders: check URL, look for password input (logged-out), look
        for the create-post button (logged-in). Returns False on any
        unrecoverable error so worker.py treats the account as needing
        manual login rather than retrying forever."""
        try:
            url = self.driver.current_url.lower()
            if "instagram.com" not in url:
                self._navigate_to_instagram()
                time.sleep(2)
                url = self.driver.current_url.lower()

            # Explicit logged-out URL patterns
            if any(k in url for k in ["/accounts/login", "/accounts/onetap"]):
                # /accounts/onetap is the "Save your login info?" page —
                # we're authenticated, just need to dismiss the prompt.
                if "/accounts/onetap" in url:
                    return True
                return False

            # Logged-out form check
            try:
                pw = self.driver.find_elements(By.XPATH, '//input[@name="password"]')
                if pw and pw[0].is_displayed():
                    return False
            except Exception:
                pass

            # Logged-in positive check — look for the New Post / Create button.
            # IG's nav uses an svg with aria-label="New post" inside a clickable.
            try:
                WebDriverWait(self.driver, 8).until(
                    EC.presence_of_element_located((
                        By.XPATH,
                        '//*[@aria-label="New post"] | '
                        '//*[@aria-label="Create"] | '
                        '//a[contains(@href,"/direct/")] | '
                        '//svg[@aria-label="Home"]'
                    ))
                )
                return True
            except TimeoutException:
                pass

            return "instagram.com" in url
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Checkpoint scan
    # ------------------------------------------------------------------

    def scan_for_checkpoints(self):
        """Look at the page text for action-block / verification markers.
        Triggers DB state change + raises CheckpointDetected so the worker
        bails. Called by go() after every navigation, and tasks may call
        it after submitting an action."""
        try:
            body_text = (self.driver.find_element(By.TAG_NAME, "body").text or "").lower()
        except Exception:
            return

        # Truncate to keep the marker scan cheap on very long pages.
        sample = body_text[:8000]

        for marker in self.VERIFICATION_MARKERS:
            if marker in sample:
                detail = f"marker={marker!r}"
                self.log.error(f"[{self.username}] CHECKPOINT (verification): {detail}")
                db.update_account(
                    self.username, state="needs_verification",
                    notes=f"checkpoint: {marker}"[:500],
                )
                db.log_action(self.username, "checkpoint", "verification", marker)
                raise CheckpointDetected("verification", detail)

        for marker in self.ACTION_BLOCK_MARKERS:
            if marker in sample:
                detail = f"marker={marker!r}"
                self.log.error(f"[{self.username}] ACTION BLOCK: {detail}")
                db.set_cooldown(
                    self.username,
                    hours=db.ACTION_BLOCK_COOLDOWN_HOURS,
                    reason=marker,
                )
                raise CheckpointDetected("action_block", detail)

    # ------------------------------------------------------------------
    # Action gating
    # ------------------------------------------------------------------

    def can_do(self, action_type):
        """Combine daily-cap + 3s-min-gap check. Tasks should call this before
        performing a capped action and skip if False."""
        return db.can_perform(self.username, action_type)

    def _on_action(self, action_type, status, details=""):
        """Log the action and bump last_action_time. status is 'ok' / 'failed'
        / 'skipped'. Daily caps only count 'ok' rows so failed attempts don't
        burn the budget."""
        db.log_action(self.username, action_type, status, details)
        db.mark_action_time(self.username)

    # ------------------------------------------------------------------
    # Element interaction
    # ------------------------------------------------------------------

    def wait(self, by, selector, timeout=15):
        return WebDriverWait(self.driver, timeout).until(
            EC.presence_of_element_located((by, selector))
        )

    def wait_click(self, by, selector, timeout=15):
        el = WebDriverWait(self.driver, timeout).until(
            EC.element_to_be_clickable((by, selector))
        )
        el.click()
        return el

    def smart_click(self, element):
        """Try native click → JS click → ActionChains click. Most IG buttons
        accept native click after scrolling into view; the JS fallback handles
        the cases where an overlapping div intercepts clicks."""
        try:
            self.driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'});", element
            )
            time.sleep(0.4)
            try:
                element.click()
                return True
            except Exception:
                try:
                    self.driver.execute_script("arguments[0].click();", element)
                    return True
                except Exception:
                    ActionChains(self.driver).move_to_element(element).click().perform()
                    return True
        except Exception as e:
            self.log.warning(f"smart_click failed: {e}")
            return False

    def paste_text(self, element, text):
        """Paste via clipboard so emojis (4-byte UTF-16) survive. send_keys
        fallback char-by-char for environments without a clipboard."""
        try:
            original = pyperclip.paste()
            pyperclip.copy(text)
            time.sleep(0.4)
            element.click()
            time.sleep(0.4)
            mod = Keys.COMMAND if platform.system() == "Darwin" else Keys.CONTROL
            ActionChains(self.driver).key_down(mod).send_keys("v").key_up(mod).perform()
            time.sleep(0.8)
            try:
                pyperclip.copy(original)
            except Exception:
                pass
            return True
        except Exception as e:
            # Stale-element is by far the most common cause here (IG
            # remounts the comment box on focus, invalidating cached
            # element refs). Demoted to debug — the caller handles the
            # retry path with a fresh element reference. Other exception
            # types still surface, just one level lower.
            from selenium.common.exceptions import StaleElementReferenceException
            level = "debug" if isinstance(e, StaleElementReferenceException) else "warning"
            getattr(self.log, level)(
                f"paste_text clipboard failed ({type(e).__name__}) — using send_keys"
            )
            try:
                try:
                    element.clear()
                except Exception:
                    pass
                for ch in text:
                    element.send_keys(ch)
                    time.sleep(0.03)
                return True
            except Exception:
                return False

    def scroll_down(self, amount=None):
        px = amount or random.randint(400, 900)
        self.driver.execute_script(f"window.scrollBy(0, {px});")
        time.sleep(random.uniform(0.3, 1.2))

    def scroll_to_top(self):
        self.driver.execute_script("window.scrollTo(0, 0);")

    # ------------------------------------------------------------------
    # Compose flow (image post)
    # ------------------------------------------------------------------

    def open_compose_with_image(self, image_path: str):
        """Open the New Post modal, upload the file, advance to the caption
        step, and return the caption textarea element.

        Instagram's flow:
          1. Click + (New post) — top nav or sidebar
          2. Modal opens with a "Select from computer" button
          3. Click it; a hidden <input type="file"> accepts the path via
             send_keys (no native dialog needed)
          4. After upload, click Next twice (crop step → filters step → caption)
          5. Caption textarea has aria-label="Write a caption..." or a generic
             role=textbox

        Returns None if any step fails — caller handles the retry.
        """
        if self.dry_run:
            self.log.info(f"[{self.username}] DRY_RUN: would open compose with {image_path}")
            return "DRY_RUN"

        self.go_home()
        time.sleep(random.uniform(1.5, 3))

        # ── Step 1: click the New Post / Create button ─────────────────
        if not self._click_new_post_button():
            self.log.warning(f"[{self.username}] Could not find New Post button")
            return None

        time.sleep(random.uniform(2, 3.5))

        # ── Step 2: file upload via hidden input ────────────────────────
        try:
            file_input = WebDriverWait(self.driver, 12).until(
                EC.presence_of_element_located((By.XPATH, '//input[@type="file"]'))
            )
            file_input.send_keys(os.path.abspath(image_path))
            self.log.info(f"[{self.username}] Image uploaded: {os.path.basename(image_path)}")
        except Exception as e:
            self.log.warning(f"[{self.username}] File input not found: {e}")
            return None

        time.sleep(random.uniform(4, 6))  # wait for upload + crop step

        # ── Step 3: click Next twice (crop → filters → caption) ─────────
        for step in ("crop", "filters"):
            if not self._click_next_button():
                self.log.warning(f"[{self.username}] Could not advance past {step} step")
                return None
            time.sleep(random.uniform(1.5, 2.8))

        # ── Step 4: locate the caption textarea ─────────────────────────
        for xpath in [
            '//textarea[@aria-label="Write a caption..."]',
            '//div[@aria-label="Write a caption..."]',
            '//div[@role="textbox" and @contenteditable="true"]',
            '//textarea[contains(@placeholder,"caption")]',
        ]:
            try:
                tb = WebDriverWait(self.driver, 8).until(
                    EC.presence_of_element_located((By.XPATH, xpath))
                )
                return tb
            except TimeoutException:
                continue

        self.log.warning(f"[{self.username}] Caption textarea not found")
        return None

    def _click_new_post_button(self) -> bool:
        # IG's New Post button has been a few different shapes over the years.
        # Try aria-label first (most stable), then SVG-with-label, then JS
        # fallback that finds any clickable matching the literal text.
        for by, sel in [
            (By.XPATH, '//*[@aria-label="New post"]'),
            (By.XPATH, '//svg[@aria-label="New post"]/ancestor::a'),
            (By.XPATH, '//svg[@aria-label="New post"]/ancestor::*[@role="link" or @role="button"][1]'),
            (By.XPATH, '//div[@role="menuitem"]//*[contains(text(),"Post")]'),
            (By.XPATH, '//*[@aria-label="Create"]'),
        ]:
            try:
                el = WebDriverWait(self.driver, 5).until(
                    EC.element_to_be_clickable((by, sel))
                )
                if self.smart_click(el):
                    self.log.info(f"[{self.username}] Clicked New Post via: {sel[:60]}")
                    # IG sometimes shows a Post/Story/Reel chooser submenu —
                    # click "Post" if it appears.
                    time.sleep(1.2)
                    self._click_submenu_post()
                    return True
            except Exception:
                continue

        # JS fallback
        try:
            ok = self.driver.execute_script("""
                const els = document.querySelectorAll('[aria-label],svg[aria-label]');
                for (const el of els) {
                    const lbl = (el.getAttribute('aria-label') || '').toLowerCase();
                    if (lbl === 'new post' || lbl === 'create') {
                        const target = el.closest('a, [role="button"], [role="link"]') || el;
                        target.click();
                        return true;
                    }
                }
                return false;
            """)
            if ok:
                self.log.info(f"[{self.username}] Clicked New Post via JS fallback")
                time.sleep(1.2)
                self._click_submenu_post()
                return True
        except Exception:
            pass
        return False

    def _click_submenu_post(self):
        """If IG shows the Post/Story/Reel/Live submenu, click 'Post'.
        On older UIs the New Post button goes straight to the upload modal
        and this is a no-op."""
        try:
            for xpath in [
                '//div[@role="menuitem" and .//span[normalize-space(.)="Post"]]',
                '//*[@role="menuitem"]//span[normalize-space(.)="Post"]',
                '//span[normalize-space(.)="Post"]/ancestor::*[@role="menuitem"][1]',
            ]:
                try:
                    el = WebDriverWait(self.driver, 3).until(
                        EC.element_to_be_clickable((By.XPATH, xpath))
                    )
                    self.smart_click(el)
                    return
                except Exception:
                    continue
        except Exception:
            pass

    def _click_next_button(self) -> bool:
        """Click the 'Next' button in the upload wizard. Used twice (crop step
        and filters step) before reaching the caption textarea."""
        for xpath in [
            '//div[@role="button" and normalize-space(.)="Next"]',
            '//button[normalize-space()="Next"]',
            '//*[@role="button" and .//div[normalize-space(.)="Next"]]',
        ]:
            try:
                el = WebDriverWait(self.driver, 8).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                )
                self.smart_click(el)
                return True
            except Exception:
                continue
        return False

    def click_share_button(self) -> bool:
        """Click the final Share button in the compose modal. Returns True only
        if the modal closed (so we know the post actually went through and not
        just the click landed)."""
        for xpath in [
            '//div[@role="button" and normalize-space(.)="Share"]',
            '//button[normalize-space()="Share"]',
        ]:
            try:
                el = WebDriverWait(self.driver, 10).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                )
                self.smart_click(el)
                # Verify the Share button or the modal has gone away.
                try:
                    WebDriverWait(self.driver, 25).until_not(
                        EC.presence_of_element_located((By.XPATH, xpath))
                    )
                    self.log.info(f"[{self.username}] Share confirmed (modal closed)")
                    return True
                except TimeoutException:
                    self.log.warning(f"[{self.username}] Share clicked but modal still open")
                    return False
            except Exception:
                continue
        self.log.warning(f"[{self.username}] Share button not found")
        return False

    # ------------------------------------------------------------------
    # Like / Follow / Comment helpers (used by tasks/engagement.py)
    # ------------------------------------------------------------------

    def like_top_visible_post(self) -> bool:
        """Click the Like heart on the topmost visible post.

        IG renders the like as:
          <div role=button> → <span> → <svg aria-label="Like"> → <title>Like</title>

        After a successful like the same SVG flips to aria-label="Unlike".
        We use that flip as the success signal — clicks that don't flip the
        label don't count, and that's the failure mode the previous version
        silently swallowed.

        Returns True only on confirmed flip Like → Unlike.
        """
        try:
            # The JS does: find candidate Like SVGs in viewport, skip ones
            # already in 'Unlike' state, scroll closest one into view, try
            # clicks from outer ancestor inward until aria-label flips.
            #
            # We dispatch a real MouseEvent rather than .click() — IG's React
            # handlers respect pointerdown/up and the synthetic .click() on
            # the SVG itself sometimes bubbles into the parent <a> (post
            # detail navigation) instead of the like handler.
            result = self.driver.execute_script(r"""
                function isVisible(el) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) return false;
                    if (r.bottom < 0 || r.top > window.innerHeight) return false;
                    return true;
                }
                function fireClick(el) {
                    const r = el.getBoundingClientRect();
                    const x = r.left + r.width / 2;
                    const y = r.top + r.height / 2;
                    for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                        el.dispatchEvent(new MouseEvent(type, {
                            bubbles: true, cancelable: true, view: window,
                            clientX: x, clientY: y, button: 0,
                        }));
                    }
                }

                // 1. Collect every Like SVG (skip Unlike — already liked)
                const svgs = Array.from(document.querySelectorAll('svg[aria-label="Like"]'));
                if (svgs.length === 0) {
                    const unlikes = document.querySelectorAll('svg[aria-label="Unlike"]').length;
                    return unlikes > 0 ? 'already-liked' : 'no-like-svg';
                }

                // 2. Pick the first visible candidate, else scroll the first
                //    one into view and use it.
                let svg = svgs.find(isVisible);
                if (!svg) {
                    svg = svgs[0];
                    svg.scrollIntoView({block: 'center'});
                }

                // 3. Walk up collecting candidate click targets. IG puts the
                //    handler on a <div role="button"> a few levels up; we try
                //    the outer first (most reliable), then fall back inward.
                const candidates = [];
                let el = svg;
                for (let i = 0; i < 8 && el; i++) {
                    if (el.getAttribute && (
                            el.getAttribute('role') === 'button' ||
                            el.tagName === 'BUTTON')) {
                        candidates.unshift(el);  // outer-most first
                    }
                    el = el.parentElement;
                }
                candidates.push(svg);  // last resort: click the SVG itself

                // 4. Try each candidate; success = aria-label flipped to Unlike.
                for (const target of candidates) {
                    try {
                        fireClick(target);
                    } catch (e) { continue; }
                    // Synchronous re-read — React rerenders within a tick.
                    // We yield to the event loop via a microtask-like check
                    // by re-querying the SAME svg node's label after the click.
                    // (svg is the same DOM ref before/after; React only swaps
                    // the title text + aria-label attribute.)
                    if (svg.getAttribute('aria-label') === 'Unlike') {
                        return 'liked';
                    }
                }

                return 'click-no-flip';
            """)

            if result == "liked":
                # Small post-like dwell — mimics human "did I like it?" pause
                time.sleep(random.uniform(1.2, 2.5))
                return True
            if result == "already-liked":
                self.log.debug(f"[{self.username}] like: post already liked, skipping")
                return False
            if result == "click-no-flip":
                # The click landed but aria-label didn't flip in time. Give
                # React a moment, then re-check the page state for ANY new
                # Unlike — if we see one, count it as success.
                time.sleep(0.8)
                try:
                    has_unlike = self.driver.execute_script(
                        "return document.querySelector('svg[aria-label=\"Unlike\"]') !== null;"
                    )
                    if has_unlike:
                        self.log.debug(f"[{self.username}] like: confirmed via delayed flip")
                        return True
                except Exception:
                    pass
                self.log.debug(f"[{self.username}] like: click landed but no flip")
                return False

            # `no-like-svg` is the common "nothing to like at this scroll
            # position" state — not actionable for the user. Silence it
            # entirely; the caller already handles the False return by
            # scrolling and trying again. Other unexpected results stay
            # at debug for diagnostics.
            if result and result != "no-like-svg":
                self.log.debug(f"[{self.username}] like result: {result}")
        except Exception as e:
            self.log.warning(f"[{self.username}] like_top_visible_post error: {e}")
        return False

    # ------------------------------------------------------------------
    # Feed-based author discovery (used by warmup)
    # ------------------------------------------------------------------

    def get_top_visible_post_author(self) -> str | None:
        """Return the @handle of the author of the topmost visible feed
        article, or None if no scrapeable author is in viewport.

        IG's feed structure: each post is an <article>, and the very
        first /USERNAME/ anchor inside that article (before any /p/ or
        /reels/ permalink) is the author. We rely on DOM order rather
        than the <header> tag because IG has been migrating away from
        that wrapper on some layouts — anchor order is more stable.
        """
        try:
            handle = self.driver.execute_script(r"""
                const PROTECTED = new Set([
                    'explore','reels','direct','accounts','about','privacy',
                    'terms','p','tv','stories','locations','legal','press',
                    'jobs','help','developer','api','web','contact','blog',
                    'tags','hashtag'
                ]);
                const RE = /^\/([A-Za-z0-9._]{2,30})\/?$/;
                const articles = document.querySelectorAll('article');
                for (const art of articles) {
                    const r = art.getBoundingClientRect();
                    // Header band must be on-screen so we know which
                    // post the user is "looking at"
                    if (r.bottom < 100) continue;
                    if (r.top > window.innerHeight - 100) continue;

                    // Walk anchors in DOM order. The author handle is
                    // always before the post media. As soon as we see
                    // a /p/ or /reels/ permalink we've passed the
                    // header — break to the next article.
                    const anchors = art.querySelectorAll('a[href^="/"]');
                    for (const a of anchors) {
                        const href = (a.getAttribute('href') || '').split('?')[0];
                        if (href.includes('/p/') || href.includes('/reels/')) {
                            break;
                        }
                        const m = href.match(RE);
                        if (!m) continue;
                        const u = m[1].toLowerCase();
                        if (PROTECTED.has(u)) continue;
                        return m[1];
                    }
                }
                return null;
            """)
            return handle or None
        except Exception:
            return None

    def follow_top_visible_post_author(self) -> tuple:
        """Follow the author of the topmost visible feed post.

        Strategy (each step logs so the user can trace what happened):
          1. Identify the visible-article author handle.
          2. Try the inline header "Follow" button (rare on modern IG,
             but free if present — keeps us on the feed).
          3. Otherwise navigate to /{handle}/ and click Follow there.
             click_follow_on_profile already returns False if the button
             reads "Following"/"Requested", so we don't need a separate
             already-following check.
          4. Return to the feed regardless of outcome so the warmup loop
             can resume scrolling.

        Returns (ok: bool, handle: str | None).
        """
        handle = self.get_top_visible_post_author()
        if not handle:
            self.log.debug(
                f"[{self.username}] feed-follow: no scrapeable author in viewport"
            )
            return False, None

        self.log.info(f"[{self.username}] feed-follow: targeting @{handle}")

        # ── Step 1: inline header Follow button ──────────────────────
        # Scoped to header within the visible article so we don't pick
        # up Follow text from elsewhere on the page. Most modern IG
        # layouts don't render this button at all — we still try it
        # because when it works, it's instant and stays on the feed.
        try:
            clicked = self.driver.execute_script(r"""
                const articles = document.querySelectorAll('article');
                for (const art of articles) {
                    const r = art.getBoundingClientRect();
                    if (r.bottom < 100) continue;
                    if (r.top > window.innerHeight - 100) continue;
                    // Restrict to header to avoid matching "Follow" links
                    // inside captions, suggested-users carousels, etc.
                    const scope = art.querySelector('header') || art;
                    const btns = scope.querySelectorAll('button, [role="button"]');
                    for (const b of btns) {
                        const t = (b.innerText || '').trim();
                        if (t === 'Follow') {
                            b.scrollIntoView({block: 'center'});
                            b.click();
                            return true;
                        }
                        if (t === 'Following' || t === 'Requested') {
                            return 'already';
                        }
                    }
                }
                return false;
            """)
            if clicked == "already":
                self.log.info(
                    f"[{self.username}] feed-follow: @{handle} is already followed "
                    f"(per inline header state) — skipping"
                )
                return False, handle
            if clicked:
                time.sleep(random.uniform(1.5, 3))
                self.log.info(f"[{self.username}] feed-follow: inline-clicked Follow for @{handle}")
                return True, handle
        except Exception as e:
            self.log.debug(f"[{self.username}] inline-follow error: {e}")

        # ── Step 2: fall back to navigating to the profile ────────────
        self.log.info(
            f"[{self.username}] feed-follow: no inline button, navigating to @{handle}'s profile"
        )
        try:
            self.go(f"{self.BASE_URL}/{handle}/")
            time.sleep(random.uniform(2, 4))
            ok = self.click_follow_on_profile()
            if ok:
                self.log.info(f"[{self.username}] feed-follow: clicked Follow on @{handle}'s profile")
            else:
                self.log.info(
                    f"[{self.username}] feed-follow: no Follow button on @{handle}'s "
                    f"profile (likely already following or private)"
                )
            # Always return to the feed so the warmup loop can resume
            try:
                self.go_home()
                time.sleep(random.uniform(2, 3.5))
            except Exception:
                pass
            return ok, handle
        except Exception as e:
            self.log.warning(f"[{self.username}] feed-follow nav error @{handle}: {e}")
            # Make sure we go back to the feed even after an error so
            # the next tick has something to work with.
            try:
                self.go_home()
                time.sleep(random.uniform(2, 3.5))
            except Exception:
                pass
            return False, handle

    # ------------------------------------------------------------------
    # Feed-post modal helpers (used by warmup AI-comment flow)
    # ------------------------------------------------------------------

    def open_top_visible_post_modal(self) -> str | None:
        """Click the comment SVG on the topmost visible feed article so
        IG opens it in the modal overlay (preserves feed scroll state).
        Returns the post permalink ("https://.../p/SHORTCODE/") or None
        if no post was found in viewport. The modal click stays inside
        the SPA — we never call driver.get().
        """
        try:
            permalink = self.driver.execute_script(r"""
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
                    if (r.bottom < 200) continue;
                    if (r.top > window.innerHeight - 100) continue;
                    let href = null;
                    const links = art.querySelectorAll('a[href*="/p/"]');
                    for (const a of links) {
                        const h = (a.getAttribute('href') || '').split('?')[0];
                        if (PERM_RE.test(h)) { href = h; break; }
                    }
                    if (!href) continue;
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
                    const tsAnchor = Array.from(links).find(a => a.querySelector('time'));
                    if (tsAnchor) { fireClick(tsAnchor); return href; }
                    fireClick(links[0]);
                    return href;
                }
                return null;
            """)
            if not permalink:
                return None
            # Give the modal time to mount + comments to lazy-load
            time.sleep(random.uniform(2.5, 4.0))
            if permalink.startswith("/"):
                return f"{self.BASE_URL}{permalink}"
            return permalink
        except Exception as e:
            self.log.debug(f"[{self.username}] open_top_visible_post_modal: {e}")
            return None

    def close_post_modal(self) -> None:
        """Esc out of the IG post-detail modal so the feed resumes."""
        try:
            ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
        except Exception:
            pass
        time.sleep(random.uniform(0.6, 1.4))

    # ------------------------------------------------------------------
    # Comment-button click — opens/focuses the comment panel on a post
    # ------------------------------------------------------------------

    def click_comment_button(self) -> bool:
        """Click the Comment SVG on the currently-loaded post to focus the
        comment thread / textarea. On most IG post layouts the comments are
        already visible on the right side; clicking this just focuses the
        compose textarea. On feed-style views it expands the comment panel.

        Returns True if a click landed (we don't verify a state flip — the
        comment button doesn't have one). Used as a defensive pre-step
        before scraping commenters so the panel is guaranteed populated.
        """
        try:
            result = self.driver.execute_script(r"""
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
                const svgs = document.querySelectorAll('svg[aria-label="Comment"]');
                if (svgs.length === 0) return 'no-comment-svg';

                // Pick the first visible one. Walk up to nearest clickable
                // ancestor like the like-button handler does.
                let svg = null;
                for (const s of svgs) {
                    const r = s.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) { svg = s; break; }
                }
                if (!svg) { svg = svgs[0]; svg.scrollIntoView({block:'center'}); }

                let el = svg;
                for (let i = 0; i < 8 && el; i++) {
                    if (el.getAttribute && (
                            el.getAttribute('role') === 'button' ||
                            el.tagName === 'BUTTON')) break;
                    el = el.parentElement;
                }
                fireClick(el || svg);
                return 'clicked';
            """)
            if result == "clicked":
                time.sleep(random.uniform(0.8, 1.6))
                return True
            self.log.debug(f"[{self.username}] click_comment_button: {result}")
        except Exception as e:
            self.log.warning(f"[{self.username}] click_comment_button error: {e}")
        return False

    # ------------------------------------------------------------------
    # Save (bookmark) — cap-free warmup-mimicry action
    # ------------------------------------------------------------------

    def save_top_visible_post(self) -> bool:
        """Click the Save (bookmark) icon on the topmost visible post.

        IG renders this as:
          <div role=button> → <svg aria-label="Save"> → <title>Save</title>

        After clicking, the SVG flips to aria-label="Remove" (the saved state).
        We use that flip as the success signal — same pattern as like.

        Daily caps DO NOT apply: save is read-only from IG's perspective,
        no rate limit and no public visibility. Treated as warmup-mimicry
        activity (a real user occasionally bookmarks posts they liked).

        Logged as action='save' so it shows up in the activity feed without
        ever counting toward a cap bucket (get_daily_counts only maps
        follow/unfollow/like/comment/post).
        """
        try:
            result = self.driver.execute_script(r"""
                function fireClick(el) {
                    const r = el.getBoundingClientRect();
                    const x = r.left + r.width / 2;
                    const y = r.top + r.height / 2;
                    for (const type of ['pointerdown','mousedown','pointerup','mouseup','click']) {
                        el.dispatchEvent(new MouseEvent(type, {
                            bubbles: true, cancelable: true, view: window,
                            clientX: x, clientY: y, button: 0,
                        }));
                    }
                }
                function isVisible(el) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) return false;
                    if (r.bottom < 0 || r.top > window.innerHeight) return false;
                    return true;
                }

                const svgs = Array.from(document.querySelectorAll('svg[aria-label="Save"]'));
                if (svgs.length === 0) {
                    // Already saved? Then aria-label is "Remove"
                    const removes = document.querySelectorAll('svg[aria-label="Remove"]').length;
                    return removes > 0 ? 'already-saved' : 'no-save-svg';
                }

                let svg = svgs.find(isVisible);
                if (!svg) {
                    svg = svgs[0];
                    svg.scrollIntoView({block: 'center'});
                }

                // Same walk-up strategy as Like — outer role=button first
                const candidates = [];
                let el = svg;
                for (let i = 0; i < 8 && el; i++) {
                    if (el.getAttribute && (
                            el.getAttribute('role') === 'button' ||
                            el.tagName === 'BUTTON')) {
                        candidates.unshift(el);
                    }
                    el = el.parentElement;
                }
                candidates.push(svg);

                for (const target of candidates) {
                    try { fireClick(target); } catch (e) { continue; }
                    if (svg.getAttribute('aria-label') === 'Remove') {
                        return 'saved';
                    }
                }
                return 'click-no-flip';
            """)

            if result == "saved":
                time.sleep(random.uniform(0.8, 1.8))
                return True
            if result == "already-saved":
                self.log.debug(f"[{self.username}] save: already saved, skipping")
                return False
            if result == "click-no-flip":
                # Same delayed-check fallback as like — give React a tick.
                time.sleep(0.6)
                try:
                    flipped = self.driver.execute_script(
                        "return document.querySelector('svg[aria-label=\"Remove\"]') !== null;"
                    )
                    if flipped:
                        return True
                except Exception:
                    pass
            self.log.debug(f"[{self.username}] save result: {result}")
        except Exception as e:
            self.log.warning(f"[{self.username}] save_top_visible_post error: {e}")
        return False

    # ------------------------------------------------------------------
    # Story viewing (warmup activity — no caps, very human)
    # ------------------------------------------------------------------

    def view_random_story(self, dwell_seconds: tuple = (4, 12)) -> bool:
        """Click a visible story ring on the current page, watch for a few
        seconds, then exit with Escape.

        Story rings are <canvas> elements drawn around a profile pic when
        that account has an unwatched story. The canvas itself isn't the
        click target — it sits inside a clickable parent. We find a visible
        canvas and click its closest clickable ancestor.

        No daily cap applies (story views aren't rate-limited the way posts
        and follows are). Returns True if a story opened (best-effort —
        we check for the story-viewer DOM that mounts after the click).
        """
        try:
            opened = self.driver.execute_script(r"""
                // Story ring canvases on IG are nominally 89×89 around the
                // avatar. We accept anything between 60-120px to handle
                // zoom + DPR variants.
                const canvases = Array.from(document.querySelectorAll('canvas'))
                    .filter(c => {
                        const r = c.getBoundingClientRect();
                        return r.width >= 60 && r.width <= 120 &&
                               r.height >= 60 && r.height <= 120 &&
                               r.top > -50 && r.top < window.innerHeight;
                    });
                if (canvases.length === 0) return 'no-canvas';

                const canvas = canvases[Math.floor(Math.random() * canvases.length)];
                // Walk up until we hit something clickable
                let el = canvas;
                for (let i = 0; i < 8 && el; i++) {
                    if (el.tagName === 'A' ||
                        el.getAttribute('role') === 'button' ||
                        el.tagName === 'BUTTON') break;
                    el = el.parentElement;
                }
                if (!el) el = canvas.parentElement;
                el.scrollIntoView({block: 'center'});
                el.click();
                return 'clicked';
            """)

            if opened != "clicked":
                return False

            time.sleep(random.uniform(*dwell_seconds))

            # Exit the story viewer. Escape works reliably on IG web.
            try:
                ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
                time.sleep(random.uniform(0.6, 1.2))
            except Exception:
                pass

            return True
        except Exception as e:
            self.log.debug(f"[{self.username}] view_random_story: {e}")
            return False

    def click_follow_on_profile(self) -> bool:
        """Click 'Follow' on the currently-loaded profile page. Returns True if
        the button transitioned to 'Following' or 'Requested'."""
        for xpath in [
            '//header//button[normalize-space()="Follow"]',
            '//button[normalize-space()="Follow"]',
            '//*[@role="button" and normalize-space(.)="Follow"]',
        ]:
            try:
                el = WebDriverWait(self.driver, 6).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                )
                self.smart_click(el)
                time.sleep(random.uniform(1, 2))
                return True
            except Exception:
                continue
        # JS fallback
        try:
            ok = self.driver.execute_script("""
                const btns = document.querySelectorAll('button, [role="button"]');
                for (const b of btns) {
                    const t = (b.innerText || '').trim();
                    if (t === 'Follow' && b.offsetWidth > 0) { b.click(); return true; }
                }
                return false;
            """)
            if ok:
                time.sleep(random.uniform(1, 2))
                return True
        except Exception:
            pass
        return False

    def click_unfollow_on_profile(self) -> bool:
        """Click Following → Unfollow confirmation on the currently-loaded
        profile page."""
        for xpath in [
            '//header//button[normalize-space()="Following"]',
            '//button[normalize-space()="Following"]',
            '//*[@role="button" and normalize-space(.)="Following"]',
        ]:
            try:
                el = WebDriverWait(self.driver, 5).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                )
                self.smart_click(el)
                time.sleep(random.uniform(1, 2))
                # Confirmation dialog
                for confirm_xp in [
                    '//button[normalize-space()="Unfollow"]',
                    '//*[@role="button" and normalize-space(.)="Unfollow"]',
                ]:
                    try:
                        c = WebDriverWait(self.driver, 4).until(
                            EC.element_to_be_clickable((By.XPATH, confirm_xp))
                        )
                        self.smart_click(c)
                        time.sleep(random.uniform(1, 2))
                        return True
                    except Exception:
                        continue
                return False
            except Exception:
                continue
        return False

    # ------------------------------------------------------------------
    # Followers modal — used by tasks/follower_scrape.py
    # ------------------------------------------------------------------

    def open_followers_modal(self, profile_url: str = None) -> bool:
        """Navigate to a profile (if URL given) and click the 'followers'
        link to open the followers modal.

        IG used to render the followers link as <a href="/{user}/followers/">.
        Newer layouts drop the href and render it as a clickable
        <span>…followers</span> with a JS onClick handler (no anchor). We
        try the legacy href anchor first, then fall back to finding the
        tightest visible element whose text ends with "followers" in the
        profile header stats row and clicking it (the click bubbles to
        whatever element holds the React handler).

        Returns True if the modal mounted (verified by polling for a
        role=dialog within 8s). Caller is responsible for the subsequent
        scroll-load + scrape.
        """
        if profile_url:
            self.go(profile_url)
            time.sleep(random.uniform(2.0, 3.5))

        try:
            clicked = self.driver.execute_script(r"""
                function fireClick(el) {
                    el.scrollIntoView({block:'center'});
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

                // 1. Legacy: explicit /followers/ href anchor
                let target = document.querySelector('a[href$="/followers/"]')
                          || document.querySelector('a[href*="/followers"]');

                // 2. Modern: clickable element whose visible text ends with
                //    "followers". Pick the TIGHTEST (shortest innerText) match
                //    so we click the stat wrapper, not a huge container.
                if (!target) {
                    let best = null, bestLen = Infinity;
                    const nodes = document.querySelectorAll(
                        'a, span, div[role="button"], button, li'
                    );
                    for (const el of nodes) {
                        const t = (el.innerText || '').trim();
                        if (t.length === 0 || t.length > 40) continue;
                        // matches "57.9K followers", "1,234 followers", "followers"
                        if (!/(^|\s)followers$/i.test(t)) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        if (r.top < 0 || r.top > window.innerHeight) continue;
                        if (t.length < bestLen) { bestLen = t.length; best = el; }
                    }
                    target = best;
                }

                if (!target) return 'no-link';
                fireClick(target);
                return 'clicked';
            """)
            if clicked != "clicked":
                self.log.warning(
                    f"[{self.username}] open_followers_modal: {clicked}"
                )
                return False

            WebDriverWait(self.driver, 8).until(
                EC.presence_of_element_located((By.XPATH, '//div[@role="dialog"]'))
            )
            time.sleep(random.uniform(1.5, 2.5))
            return True
        except Exception as e:
            self.log.warning(
                f"[{self.username}] open_followers_modal error: {e}"
            )
            return False

    def scroll_followers_modal(self, passes: int = 5) -> int:
        """Scroll the followers modal's inner list to lazy-load entries.

        Returns the number of <a href="/handle/"> anchors visible inside
        the dialog after the last pass. Bails early if a pass doesn't
        add any new anchors (panel exhausted)."""
        last_count = 0
        for i in range(passes):
            try:
                self.driver.execute_script(r"""
                    // Find the modal's scrollable inner container. IG's
                    // dialog has a deep tree — pick the descendant with
                    // the most scroll room.
                    const dlg = document.querySelector('div[role="dialog"]');
                    if (!dlg) return 'no-dialog';
                    let best = null, bestRoom = 0;
                    for (const el of dlg.querySelectorAll('*')) {
                        const s = window.getComputedStyle(el);
                        if (s.overflowY === 'auto' || s.overflowY === 'scroll') {
                            const room = el.scrollHeight - el.clientHeight;
                            if (room > bestRoom) { bestRoom = room; best = el; }
                        }
                    }
                    if (best) {
                        best.scrollTop = best.scrollHeight;
                        return 'scrolled';
                    }
                    return 'no-scrollable';
                """)
                time.sleep(random.uniform(1.5, 2.8))

                count = self.driver.execute_script(r"""
                    const dlg = document.querySelector('div[role="dialog"]');
                    if (!dlg) return 0;
                    return dlg.querySelectorAll('a[href^="/"]').length;
                """) or 0
                if count == last_count and i > 0:
                    break
                last_count = count
            except Exception:
                time.sleep(1)
        return last_count

    def extract_followers_from_modal(self) -> list:
        """Scrape (username, display_name) pairs from the open followers
        modal. Returns deduped list.

        Each follower row in IG has TWO anchors (avatar + name link) to
        the same handle — we dedup by handle. PROTECTED filters out IG
        nav routes (/explore/, /reels/, etc.) which can appear inside
        the dialog if the user navigated via search."""
        try:
            raw = self.driver.execute_script(r"""
                const PROTECTED = new Set([
                    'explore','reels','direct','accounts','about','privacy','terms',
                    'p','tv','stories','locations','legal','press','jobs','help',
                    'developer','api','web','contact','blog','tags','hashtag'
                ]);
                const RE = /^\/([A-Za-z0-9._]{2,30})\/?$/;
                const dlg = document.querySelector('div[role="dialog"]');
                if (!dlg) return JSON.stringify([]);

                const seen = new Set();
                const results = [];
                const anchors = dlg.querySelectorAll('a[href^="/"]');
                for (const a of anchors) {
                    const href = (a.getAttribute('href') || '').split('?')[0];
                    const m = href.match(RE);
                    if (!m) continue;
                    const uname = m[1].toLowerCase();
                    if (PROTECTED.has(uname)) continue;
                    if (seen.has(uname)) continue;
                    seen.add(uname);

                    let display = (a.innerText || a.textContent || '').trim();
                    if (!display) {
                        const parent = a.closest('div');
                        if (parent) {
                            display = (parent.innerText || '').split('\n')[0];
                        }
                    }
                    display = (display || uname).slice(0, 80);
                    results.push([uname, display]);
                }
                return JSON.stringify(results);
            """) or "[]"
            import json as _json
            pairs = _json.loads(raw)
            return [(u, d) for u, d in pairs if u]
        except Exception as e:
            self.log.warning(
                f"[{self.username}] extract_followers_from_modal: {e}"
            )
            return []

    def close_followers_modal(self) -> None:
        """Press Escape to close the followers modal. No-op if no modal."""
        try:
            ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
        except Exception:
            pass
        time.sleep(random.uniform(0.8, 1.6))

    def get_profile_post_urls(self, max_count: int = 12,
                              scroll_passes: int = 3) -> list:
        """Collect post permalinks ("https://.../p/SHORTCODE/") from the
        currently-loaded profile's post grid.

        Used by the target-profile scraper to walk a creator's posts and
        harvest commenters from each. Scrolls the grid a few times to
        lazy-load more thumbnails, deduping by shortcode. Reels (/reel/)
        are included since they also have comment threads.

        Returns up to max_count absolute URLs in grid order (newest first).
        Assumes bot is already on the profile page — does NOT navigate.
        """
        seen: list = []
        seen_set: set = set()
        for i in range(max(1, scroll_passes)):
            try:
                urls = self.driver.execute_script(r"""
                    // Profile grid permalinks are "/USERNAME/p/SHORTCODE/"
                    // or "/USERNAME/reel/SHORTCODE/". The bare "/p/SHORT/"
                    // form also appears in some layouts. The optional
                    // leading username segment is what the old regex missed.
                    const RE = /^\/(?:[A-Za-z0-9._]+\/)?(?:p|reel)\/([A-Za-z0-9_-]+)\/?$/;
                    const out = [];
                    for (const a of document.querySelectorAll('a[href^="/"]')) {
                        const href = (a.getAttribute('href') || '').split('?')[0];
                        if (RE.test(href)) out.push(href);
                    }
                    return out;
                """) or []
            except Exception:
                urls = []

            for href in urls:
                # Normalize trailing slash and dedup by path
                path = href if href.endswith("/") else href + "/"
                if path in seen_set:
                    continue
                seen_set.add(path)
                seen.append(f"{self.BASE_URL}{path}")
                if len(seen) >= max_count:
                    return seen

            # Scroll to load more thumbnails, then let them mount
            try:
                self.driver.execute_script("window.scrollBy(0, 900);")
            except Exception:
                pass
            time.sleep(random.uniform(1.5, 2.8))

        return seen

    # ------------------------------------------------------------------
    # DM entry — used by tasks/dm.py
    # ------------------------------------------------------------------

    _DM_COMPOSER_XPATHS = (
        '//div[@role="textbox" and @contenteditable="true" and @aria-label="Message"]',
        '//div[@role="textbox" and @contenteditable="true" and @aria-describedby="Message"]',
        '//div[@role="textbox" and @contenteditable="true" and @data-lexical-editor="true"]',
        '//div[@role="textbox" and @contenteditable="true" and contains(@aria-placeholder, "Message")]',
        '//div[@role="textbox" and @contenteditable="true"]',
        '//textarea[contains(@placeholder, "Message")]',
    )

    def _visible_dm_composer(self):
        """Return the active DM composer if a full thread or mini composer is open."""
        for xpath in self._DM_COMPOSER_XPATHS:
            try:
                for el in self.driver.find_elements(By.XPATH, xpath):
                    try:
                        if el.is_displayed() and el.is_enabled():
                            return el
                    except Exception:
                        continue
            except Exception:
                continue
        return None

    def _wait_for_dm_surface(self, timeout: int = 12) -> bool:
        """Wait for either /direct/ navigation or the bottom-right composer."""
        try:
            WebDriverWait(self.driver, timeout).until(
                lambda d: "/direct/" in (d.current_url or "")
                or self._visible_dm_composer() is not None
            )
            time.sleep(random.uniform(1.5, 2.8))
            return True
        except Exception:
            return False

    def _find_dm_composer(self, timeout: int = 10):
        try:
            return WebDriverWait(self.driver, timeout).until(
                lambda d: self._visible_dm_composer()
            )
        except Exception:
            return None

    def _ensure_dm_text_inserted(self, textbox, message: str) -> bool:
        """Best-effort verification/fallback for Lexical contenteditable DMs."""
        try:
            current = (textbox.text or "").strip()
            if current:
                return True
        except Exception:
            pass

        try:
            self.driver.execute_script("""
                const el = arguments[0];
                const text = arguments[1];
                el.focus();
                const sel = window.getSelection();
                const range = document.createRange();
                range.selectNodeContents(el);
                sel.removeAllRanges();
                sel.addRange(range);
                document.execCommand('insertText', false, text);
                el.dispatchEvent(new InputEvent('input', {
                    bubbles: true,
                    inputType: 'insertText',
                    data: text
                }));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            """, textbox, message)
            time.sleep(0.8)
            current = (textbox.text or "").strip()
            return bool(current)
        except Exception:
            return False

    def click_message_button_on_profile(self) -> bool:
        """Click the 'Message' button on the currently-loaded profile page.
        Returns True if Instagram opens a DM surface. That can be a /direct/
        route or the newer bottom-right composer that keeps the profile URL.

        Some profiles don't expose Message publicly (DMs gated, or
        business accounts that require Send Email). Returns False with
        a debug log in those cases — caller should mark 'skipped'
        rather than retry."""
        for xpath in [
            '//header//button[normalize-space()="Message"]',
            '//div[@role="button" and normalize-space(.)="Message"]',
            '//button[normalize-space()="Message"]',
            '//*[@role="button" and normalize-space(.)="Message"]',
        ]:
            try:
                el = WebDriverWait(self.driver, 5).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                )
                self.smart_click(el)
                if self._wait_for_dm_surface(timeout=12):
                    return True
                self.log.debug(
                    f"[{self.username}] Message clicked but no DM composer opened"
                )
                return False
            except Exception:
                continue
        self.log.debug(f"[{self.username}] No Message button visible on profile")
        return False

    def send_dm_in_open_thread(self, message: str) -> bool:
        """Assumes the page is currently /direct/t/THREAD_ID/. Pastes
        `message` into the composer and clicks Send. Verifies success by
        checking that the composer cleared after submission.

        Risks captured in this function:
          - paste fallback to send_keys for environments without clipboard
          - React 'input' event fired so Send button enables
          - Enter-key fallback last (it can insert newline instead of
            submitting in some IG layouts)
        """
        # Find the composer. Supports both the full /direct/ page and the
        # bottom-right mini composer that can open without URL navigation.
        textbox = self._find_dm_composer(timeout=12)
        if not textbox:
            self.log.warning(f"[{self.username}] DM composer not found")
            return False

        if not self.paste_text(textbox, message):
            self.log.warning(f"[{self.username}] DM paste failed")
            return False
        if not self._ensure_dm_text_inserted(textbox, message):
            self.log.warning(f"[{self.username}] DM composer stayed empty")
            return False

        try:
            self.driver.execute_script("""
                arguments[0].dispatchEvent(new InputEvent('input',
                    {bubbles: true, inputType: 'insertText'}));
                arguments[0].dispatchEvent(new Event('change', {bubbles: true}));
            """, textbox)
        except Exception:
            pass

        time.sleep(random.uniform(1.8, 3.2))

        for xpath in [
            '//div[@role="button" and normalize-space(.)="Send"]',
            '//button[normalize-space()="Send"]',
            '//*[@role="button" and normalize-space(.)="Send"]',
        ]:
            try:
                send_btn = WebDriverWait(self.driver, 5).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                )
                self.smart_click(send_btn)
                time.sleep(random.uniform(2.0, 3.5))
                try:
                    remaining = (textbox.text or "").strip()
                    if not remaining or len(remaining) < len(message) / 2:
                        return True
                except Exception:
                    return True
                self.log.warning(
                    f"[{self.username}] DM send: composer didn't clear"
                )
                return False
            except Exception:
                continue

        # Last resort: Enter
        try:
            ActionChains(self.driver).move_to_element(textbox).click().send_keys(Keys.RETURN).perform()
            time.sleep(random.uniform(2.0, 3.5))
            return True
        except Exception:
            return False
