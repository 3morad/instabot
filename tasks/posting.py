"""
Image posting (v1: single image + caption).

(`from __future__ import annotations` postpones annotation evaluation so
`str | None` and `list[X]` syntax works on Python 3.9, which the brief targets.)

Carousel and Reels are deferred to v2 (per the brief). The flow:
  1. Pick an image from the per-account media folder, or content/images/ as fallback
  2. Pick a caption seed line, ask Gemini to rewrite it in the LA-girl persona
  3. open_compose_with_image() → send_keys the file path → Next, Next → caption box
  4. paste_text(caption) → click Share → wait for modal to disappear

Daily cap is enforced upstream (worker.py checks db.can_perform("post") before
calling post_image). DRY_RUN short-circuits at the open_compose layer in
core/bot.py and returns the sentinel "DRY_RUN" — we treat that as success
for log purposes and skip the rest of the flow.
"""
from __future__ import annotations

import os
import random
import time

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from tasks.checkpoints import detect_any


CONTENT_DIR = os.path.join(os.path.dirname(__file__), "..", "content")


# ─────────────────────────────────────────────────────────────────────────────
# File loading
# ─────────────────────────────────────────────────────────────────────────────

# Inline instructional lines that appear in our seed files but should never
# be treated as real content. Mirrors the Threads bot's filter so we don't
# accidentally post "add your captions here, one per line".
_PLACEHOLDER_MARKERS = (
    "add your", "replace with", "delete this", "make sure you have",
    "each post will", "one per line", "posting cycles",
    "one caption will", "picked randomly for",
)


def _load_lines(filename: str) -> list:
    """Read content/<filename>, strip blanks/comments/placeholder lines."""
    path = os.path.join(CONTENT_DIR, filename)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        out = []
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            low = line.lower()
            if any(m in low for m in _PLACEHOLDER_MARKERS):
                continue
            out.append(line)
        return out


def _pick_image(media_folder: str = "") -> str:
    """Per-account media folder first, then shared content/images/ as fallback.
    Raises FileNotFoundError so the worker can mark the post failed and move on."""
    candidates = []

    if media_folder and os.path.isdir(media_folder):
        candidates = [
            os.path.join(media_folder, f)
            for f in os.listdir(media_folder)
            if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        ]

    if not candidates:
        shared = os.path.join(CONTENT_DIR, "images")
        if os.path.isdir(shared):
            candidates = [
                os.path.join(shared, f)
                for f in os.listdir(shared)
                if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
            ]

    if not candidates:
        raise FileNotFoundError(
            f"No images in media_folder='{media_folder}' or content/images/. "
            "v1 only supports JPEG/PNG/WEBP — Reels/MP4 are deferred to v2."
        )

    return random.choice(candidates)


# ─────────────────────────────────────────────────────────────────────────────
# AI caption generation (LA-girl persona)
# ─────────────────────────────────────────────────────────────────────────────

def _generate_caption(api_key: str, example: str) -> str | None:
    """Rewrite an example caption in the LA-girl persona.
    Returns None on any error — caller should fall back to the example
    verbatim or pick a different seed."""
    if not api_key:
        return None

    prompt = (
        "You write short Instagram captions for a flirty, confident LA girl account. "
        "You sound like a real 22-year-old from Los Angeles who naturally mixes LA "
        "slang and Gen Z vocab. "
        "Word bank (don't use all — pick what fits): lowkey, highkey, no cap, periodt, "
        "fr fr, bestie, slay, ate, it's giving, rent free, understood the assignment, "
        "main character, delulu, rizz, iykyk, era, snatched, bussin, hits different, "
        "bet, real ones know, sending me, on sight, manifesting, not me ___, "
        "the way ___, okay but actually, ngl, W, unhinged. "
        "Use 1-3 emojis placed naturally — not piled at the end. "
        "Good emoji choices: 💅 ✨ 🔥 😭 💀 🫶 😩 🌸 👀 🤌 💁‍♀️ 🫡 🙏 😍 💫 🌴 "
        "Example of the vibe:\n\n"
        f'"{example}"\n\n'
        "Write ONE new caption in the same energy — 1-3 sentences max. "
        "Do NOT copy the example. No hashtags. No quotes around the output. "
        "Output ONLY the caption text."
    )

    from core.llm import complete as _llm_complete
    text = _llm_complete(
        prompt,
        api_key=api_key,
        temperature=1.0,
        max_tokens=120,
        timeout=20,
    )
    if not text:
        return None
    return text.strip('"').strip("'") or None


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def post_image(bot, image_path: str = None, caption: str = None,
               media_folder: str = "") -> bool:
    """Publish a single-image Instagram post.

    Returns True on confirmed publish (Share modal closed), False otherwise.
    Caller (worker.py) is responsible for daily-cap and sleep-window checks
    before calling this — by the time we get here, the action is approved.

    Three retry attempts at the compose level (typical failures are 'crop step
    didn't appear in time' or 'caption box didn't render'). After three,
    return False and let the worker decide whether to schedule another attempt.
    """
    from config import GEMINI_API_KEY

    log = bot.log

    # Resolve image
    if image_path is None:
        try:
            image_path = _pick_image(media_folder)
        except FileNotFoundError as e:
            log.error(f"[{bot.username}] {e}")
            bot._on_action("image_post", "failed", str(e))
            return False

    # Resolve caption
    if caption is None:
        examples = _load_lines("captions.txt")
        if not examples:
            log.warning(f"[{bot.username}] captions.txt is empty — using fallback")
            caption = "✨"
        else:
            seed = random.choice(examples)
            generated = _generate_caption(GEMINI_API_KEY, seed)
            caption = generated or seed

    log.info(
        f"[{bot.username}] Image post: {os.path.basename(image_path)} | "
        f"caption: {caption[:50]}{'…' if len(caption) > 50 else ''}"
    )

    # DRY_RUN short-circuit — bot.open_compose_with_image returns the sentinel
    # without actually opening the modal so we never touch the IG DOM.
    if bot.dry_run:
        log.info(f"[{bot.username}] DRY_RUN: skipping actual post")
        bot._on_action("image_post", "skipped", "dry_run")
        return True

    for attempt in range(1, 4):
        try:
            textbox = bot.open_compose_with_image(image_path)
            if not textbox or textbox == "DRY_RUN":
                log.warning(f"[{bot.username}] Compose did not reach caption step (attempt {attempt}/3)")
                _close_any_modal(bot)
                time.sleep(random.uniform(3, 6))
                continue

            if not bot.paste_text(textbox, caption):
                log.warning(f"[{bot.username}] Caption paste failed (attempt {attempt}/3)")
                _close_any_modal(bot)
                continue

            # Fire React synthetic events so the Share button picks up the
            # caption value and becomes enabled. IG uses controlled inputs;
            # without this, Share stays disabled even with text in the box.
            try:
                bot.driver.execute_script("""
                    arguments[0].dispatchEvent(new InputEvent('input',
                        {bubbles: true, inputType: 'insertText'}));
                    arguments[0].dispatchEvent(new Event('change', {bubbles: true}));
                """, textbox)
            except Exception:
                pass

            time.sleep(random.uniform(2, 3.5))

            if bot.click_share_button():
                log.info(f"[{bot.username}] Image post published ✓")
                bot._on_action("image_post", "ok", os.path.basename(image_path))
                # Stamp last_post_time so dashboards know when we last posted
                import data.db as db
                db.update_account(bot.username,
                                  last_post_time=__import__("datetime").datetime.utcnow().isoformat())
                # Quick post-action checkpoint scan — IG sometimes throws an
                # action-block immediately after the Share confirmation.
                detect_any(bot, raise_on_match=True)
                return True

            log.warning(f"[{bot.username}] Share click failed (attempt {attempt}/3)")
            _close_any_modal(bot)
            time.sleep(random.uniform(3, 6))

        except Exception as e:
            # CheckpointDetected propagates up to the worker; everything else
            # is a transient compose failure we retry.
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(f"[{bot.username}] Post attempt {attempt} raised: {e}")
            _close_any_modal(bot)
            time.sleep(random.uniform(3, 6))

    log.error(f"[{bot.username}] Image post failed after 3 attempts")
    bot._on_action("image_post", "failed", os.path.basename(image_path))
    return False


def _close_any_modal(bot):
    """Best-effort: press Escape to close a stuck compose dialog so the next
    retry starts from a clean home page."""
    try:
        bot.driver.execute_script("document.activeElement && document.activeElement.blur();")
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.keys import Keys
        ActionChains(bot.driver).send_keys(Keys.ESCAPE).perform()
        time.sleep(0.5)
        ActionChains(bot.driver).send_keys(Keys.ESCAPE).perform()
        time.sleep(0.5)
    except Exception:
        pass
    # If a "Discard post?" confirmation appears, click Discard.
    try:
        for xp in [
            '//button[normalize-space()="Discard"]',
            '//*[@role="button" and normalize-space(.)="Discard"]',
        ]:
            try:
                el = WebDriverWait(bot.driver, 2).until(
                    EC.element_to_be_clickable((By.XPATH, xp))
                )
                el.click()
                return
            except Exception:
                continue
    except Exception:
        pass
