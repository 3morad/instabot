"""
Checkpoint detection + login-modal dismissal.

Three responsibilities, all defensive:

  1. dismiss_login_modals — clear post-login nags ("Save your login info?",
     "Turn on notifications?", "Add Instagram to Home screen?"). Called once
     by InstagramBot.open_browser() and may be called again by tasks if a
     modal blocks a click. Idempotent — does nothing if no modal is up.

  2. detect_action_block — string-search the rendered page for IG's
     rate-limit / "Action Blocked" copy. On match, flip the account into
     state='cooldown' for ACTION_BLOCK_COOLDOWN_HOURS and raise
     CheckpointDetected so the worker bails immediately. Daily caps already
     prevent us from getting here, but IG still issues blocks based on
     cross-session signals so we treat this as a hard stop.

  3. detect_verification — match "verify it's you", "we sent you a code",
     "suspicious login". On match, flip to state='needs_verification' and
     raise — no retries, the user has to clear it manually.

All three accept a `bot` (InstagramBot) and operate on bot.driver / bot.username
so they share the standard log + DB plumbing.

Note: InstagramBot.scan_for_checkpoints() runs the same string match after
every navigation so most checkpoints are caught at the entry point. This module
is for the cases where a modal appears AFTER an action — e.g. you click follow
and IG immediately puts up an "Action Blocked" overlay.
"""
import time

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

import data.db as db
from core.bot import (
    CheckpointDetected,
    InstagramBot,  # noqa: F401  (re-exported for callers)
)


# ─────────────────────────────────────────────────────────────────────────────
# Login-modal dismissal
# ─────────────────────────────────────────────────────────────────────────────

# Buttons we want to click. Each tuple is (button_text, modal_purpose) — purpose
# is logged so it's clear in the per-account log file what nags were dismissed.
_DISMISS_BUTTONS = [
    ("Not Now",       "save_login_info"),
    ("Not now",       "save_login_info"),
    ("Save Info",     "save_login_info"),    # less safe but acceptable — clears the modal
    ("Cancel",        "add_to_home_screen"),
    ("Dismiss",       "generic_dismiss"),
    ("Maybe Later",   "notifications"),
    ("Maybe later",   "notifications"),
]


def dismiss_login_modals(bot, max_passes: int = 3):
    """Click any visible 'Not Now' / 'Cancel' / 'Maybe Later' that's commonly
    used to dismiss IG's post-login nags. Loops up to max_passes times because
    IG sometimes stacks two modals (notifications THEN add-to-home-screen).

    No-op if nothing matches. Suppresses all errors — this is a courtesy, not
    a critical step.
    """
    log = bot.log
    dismissed = 0

    for _ in range(max_passes):
        clicked_this_pass = False
        for label, purpose in _DISMISS_BUTTONS:
            try:
                # Match exact button text via XPath. We deliberately stay within
                # role=dialog when possible so we don't accidentally click a
                # similarly-labeled button in the main feed.
                xpath = (
                    f'//div[@role="dialog"]//button[normalize-space()="{label}"] | '
                    f'//div[@role="dialog"]//*[@role="button" and normalize-space(.)="{label}"]'
                )
                el = WebDriverWait(bot.driver, 2).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                )
                bot.smart_click(el)
                log.info(f"[{bot.username}] Dismissed modal: {purpose} → '{label}'")
                dismissed += 1
                clicked_this_pass = True
                time.sleep(1.2)
                break  # restart scan from top — DOM may have shifted
            except Exception:
                continue
        if not clicked_this_pass:
            break

    return dismissed


# ─────────────────────────────────────────────────────────────────────────────
# Action-block + verification detection
# ─────────────────────────────────────────────────────────────────────────────

def _page_text_lower(bot) -> str:
    try:
        body = bot.driver.find_element(By.TAG_NAME, "body").text or ""
    except Exception:
        return ""
    return body.lower()[:8000]


def detect_action_block(bot, raise_on_match: bool = True) -> bool:
    """Scan the page for IG's rate-limit copy. On match: flip state=cooldown,
    log to actions_log, optionally raise CheckpointDetected.

    Returns True if a block was detected. Tasks usually want raise_on_match=True
    so they don't continue chaining actions after a block; the worker catches
    the exception and exits.
    """
    text = _page_text_lower(bot)
    for marker in InstagramBot.ACTION_BLOCK_MARKERS:
        if marker in text:
            db.set_cooldown(
                bot.username,
                hours=db.ACTION_BLOCK_COOLDOWN_HOURS,
                reason=marker,
            )
            bot.log.error(
                f"[{bot.username}] ACTION BLOCK detected — cooldown set "
                f"({db.ACTION_BLOCK_COOLDOWN_HOURS}h). Marker: {marker!r}"
            )
            if raise_on_match:
                raise CheckpointDetected("action_block", marker)
            return True
    return False


def detect_verification(bot, raise_on_match: bool = True) -> bool:
    """Scan the page for verification / suspicious-login challenge copy.
    On match: flip state=needs_verification (red badge in the UI) and raise.

    No retries — the user has to clear it via the AdsPower window manually,
    then click Reset on the account row in the GUI.
    """
    text = _page_text_lower(bot)
    for marker in InstagramBot.VERIFICATION_MARKERS:
        if marker in text:
            db.update_account(
                bot.username, state="needs_verification",
                notes=f"checkpoint: {marker}"[:500],
            )
            db.log_action(bot.username, "checkpoint", "verification", marker)
            bot.log.error(
                f"[{bot.username}] VERIFICATION required — surfacing in UI. "
                f"Marker: {marker!r}"
            )
            if raise_on_match:
                raise CheckpointDetected("verification", marker)
            return True
    return False


def detect_any(bot, raise_on_match: bool = True) -> str:
    """Run both detectors; return the kind detected ('action_block',
    'verification') or '' for clean. Cheap to call after every action."""
    if detect_verification(bot, raise_on_match=raise_on_match):
        return "verification"
    if detect_action_block(bot, raise_on_match=raise_on_match):
        return "action_block"
    return ""
