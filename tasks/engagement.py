"""
Engagement tasks for Instagram:
  - run_outreach_comments  → visit OUTREACH_TARGETS, AI-comment on a recent post
  - run_follow_batch       → follow tier-1 users, schedule unfollow
  - run_due_unfollows      → unfollow accounts whose follow_queue.unfollow_at has passed
  - run_mass_follow        → consume scraped_users (manual UI trigger)

Every action goes through db.can_perform() before we attempt it. The 3s
inter-action gap and the daily caps (50 follow / 50 unfollow / 60 like /
20 comment / 5 post) are enforced uniformly here — no task should call
the bot's click_follow_on_profile() without first checking can_perform.
"""
from __future__ import annotations

import os
import random
import re
import time

from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

import data.db as db
from config import (
    OUTREACH_TARGETS,
    OUTREACH_COMMENTS_MIN,
    OUTREACH_COMMENTS_MAX,
    FOLLOW_BATCH_SIZE,
    UNFOLLOW_AFTER_SECONDS,
    GEMINI_API_KEY,
    PIC_COMMENT_RATIO,
)
from tasks.checkpoints import detect_any


CONTENT_DIR = os.path.join(os.path.dirname(__file__), "..", "content")

# How many commenters to follow per post visit. Hard cap, regardless of how
# many "American" names the filter returns. Keeps each post visit bounded so
# a single comment scrape can't burn a quarter of the daily follow budget.
MAX_AMERICAN_FOLLOWS_PER_POST = 5


# ─────────────────────────────────────────────────────────────────────────────
# American-name filter (Grok)
# ─────────────────────────────────────────────────────────────────────────────

def _get_llm_api_key() -> str:
    """Read the current Grok key dynamically.

    Settings can patch config.LLM_API_KEY after this module was imported, so
    the module-level GEMINI_API_KEY compatibility alias may be stale.
    """
    try:
        import config as _c
        return (
            getattr(_c, "LLM_API_KEY", "")
            or getattr(_c, "GEMINI_API_KEY", "")
            or GEMINI_API_KEY
            or ""
        )
    except Exception:
        return GEMINI_API_KEY or ""


def filter_american_names(handles: list, api_key: str = None,
                          gender: str = None, nationality: str = None,
                          fail_open: bool = True) -> list:
    """Filter Instagram handles down to likely-target users by gender +
    nationality. Returns the subset of `handles` that pass the filter.

    Args:
        handles:     list of @handles (no '@' prefix needed; case-insensitive)
        api_key:     Grok key (falls back to legacy GEMINI_API_KEY alias)
        gender:      'male' / 'female' / 'any' (default: config.FILTER_GENDER)
        nationality: 'american' / 'any' (default: config.FILTER_NATIONALITY)

    Pipeline:
        1. Local pre-filter — drops handles containing brand keywords
           (cheap, deterministic, no Grok call needed). Configurable
           via config.FILTER_BRAND_KEYWORDS.
        2. Batched Grok classification — handles split into groups of
           ~50 to keep per-request token use bounded. Prompt asks for
           JSON output, falls back to line-parse on malformed responses.
        3. Anti-hallucination filter — drops any returned handle that
           wasn't actually in our input (LLMs can occasionally invent).

    Failure handling:
        - No API key       → returns input unchanged (can't filter)
        - API error per batch → returns that batch unchanged (resilience)
        - Filter returns empty for a batch → returns empty for that batch
          (NOT input unchanged — that was the bug in the previous version
          that let women/non-Americans through)

    The result is deduplicated and preserves the input case of handles.
    """
    import config as _c

    if api_key is None:
        api_key = _get_llm_api_key()
    if gender is None:
        gender = getattr(_c, "FILTER_GENDER", "male")
    if nationality is None:
        nationality = getattr(_c, "FILTER_NATIONALITY", "american")

    if not handles:
        return []
    if not api_key:
        if not fail_open:
            raise RuntimeError(
                "Grok API key is missing. Add your xAI / Grok API Key in "
                "Settings, save the preset, then run Re-filter pool again."
            )
        # Can't run the LLM filter — return the input. The caller can
        # still apply downstream caps. Better than failing closed when
        # the user simply hasn't configured a key.
        return list(handles)

    # ── Step 1: local brand pre-filter ─────────────────────────────────
    brand_kws = tuple(getattr(_c, "FILTER_BRAND_KEYWORDS", ()))
    pre_filtered = []
    pre_excluded: list[tuple[str, str]] = []  # (handle, reason) for logging
    for h in handles:
        h_lower = h.lower()
        matched = next((kw for kw in brand_kws if kw in h_lower), None)
        if matched:
            pre_excluded.append((h, f"brand keyword '{matched}'"))
            continue
        pre_filtered.append(h)

    if not pre_filtered:
        return []

    # ── Step 2: batched Grok classification ─────────────────────────
    BATCH_SIZE = 50
    kept: list[str] = []
    for i in range(0, len(pre_filtered), BATCH_SIZE):
        batch = pre_filtered[i:i + BATCH_SIZE]
        kept.extend(_classify_batch(
            batch, api_key, gender, nationality, fail_open=fail_open,
        ))

    # Dedupe (preserve order, case-insensitive)
    seen: set[str] = set()
    deduped: list[str] = []
    for h in kept:
        key = h.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(h)

    return deduped


# Prompt template lives at module level so it's easy to read and tune.
# Few-shot examples cover the failure cases the user reported (women /
# non-Anglo / brand). The JSON output format is more reliable than
# line-separated for parse-back.

_KEEP_EXAMPLES = {
    "male": [
        "jake_lewis84   → KEEP  (Anglo male first + Anglo last)",
        "ryan.miller22  → KEEP",
        "larry_24331    → KEEP  (Larry is Anglo male)",
        "tylerbradd     → KEEP",
        "jackson_woods  → KEEP",
    ],
    "female": [
        "sarah.miller   → KEEP",
        "ashley_blake22 → KEEP",
        "emma_dawson    → KEEP",
    ],
    "any": [
        "jake_lewis84   → KEEP",
        "ashley_blake22 → KEEP",
    ],
}

_EXCLUDE_EXAMPLES = """  ashley_blake22 → EXCLUDE  (female-coded for a male filter)
  carlos_mendez  → EXCLUDE  (Hispanic, not Anglo)
  thomanna123    → EXCLUDE  (ambiguous, contains "anna")
  lovedaisy860   → EXCLUDE  (Daisy female + "love" brand-y)
  jacksonshamika67 → EXCLUDE (Shamika is female + non-Anglo)
  haris.gianna   → EXCLUDE  (Gianna is female + non-Anglo)
  leesa.gonzalezs → EXCLUDE (Hispanic surname)
  nikky_12777    → EXCLUDE  (Nikki is typically female)
  delight_clothing654 → EXCLUDE (brand)
  user_82934201  → EXCLUDE  (no recognizable name)"""


def _classify_batch(batch: list, api_key: str,
                    gender: str, nationality: str,
                    fail_open: bool = True) -> list:
    """Single Grok call for one batch. Returns the subset to KEEP.
    Returns the FULL batch unchanged on API error (resilience), or empty
    on a valid "nothing matches" verdict (we trust the model)."""
    target_desc = {
        ("male", "american"):    "AMERICAN MALES — handles likely owned by a male person with a clearly Anglo-American name",
        ("female", "american"):  "AMERICAN FEMALES — handles likely owned by a female person with a clearly Anglo-American name",
        ("any", "american"):     "AMERICANS — handles with clearly Anglo-American names",
        ("male", "any"):         "MALES — handles likely owned by a male person",
        ("female", "any"):       "FEMALES — handles likely owned by a female person",
        ("any", "any"):          "real people (not brands)",
    }.get((gender, nationality), "AMERICAN MALES — handles likely owned by a male person with a clearly Anglo-American name")

    keep_examples = "\n  ".join(_KEEP_EXAMPLES.get(gender, _KEEP_EXAMPLES["male"]))
    handles_block = "\n".join(batch)

    prompt = f"""You are filtering Instagram usernames. KEEP only handles that match: {target_desc}.

KEEP signals:
  - Contains a clearly Anglo-American {'male' if gender == 'male' else gender} first or last name
  - Common Anglo male first names: Jake, Tyler, Ryan, Brad, James, John, Michael, Chris, Matt, Mark, Sean, Kyle, Brian, Larry, Logan, Brandon, Justin, Eric, Adam, Jason, Aaron, Nathan, Daniel, Andrew, Joshua, William, Kevin, Tom, Marcus, Jackson, Jacob, Ethan, Caleb, Noah, Lucas, Mason, Logan, Cody, Travis, Wyatt
  - Common Anglo male surnames: Smith, Johnson, Williams, Brown, Jones, Miller, Davis, Wilson, Anderson, Taylor, Thomas, Moore, Martin, Lewis, Walker, Hall, Allen, Young, King, Wright, Scott, Green, Adams, Baker, Carter, Mitchell, Roberts, Phillips, Campbell, Parker, Evans, Edwards, Collins, Stewart, Morris, Murphy

EXCLUDE signals:
  - Wrong gender for the filter
  - Hispanic / Latino names (Garcia, Lopez, Martinez, Rodriguez, Gonzalez, Carlos, Juan, Miguel, etc.)
  - Asian names (Chen, Wang, Park, Kim, Nguyen, Tran, Tho, Hiroshi, Priya, etc.)
  - Arabic names (Mohamed, Ahmed, Ali, Hassan, etc.)
  - Eastern European names (Dimitri, Ivan, Olga, etc.)
  - Generic word handles (lovedaisy, sunshine_vibes)
  - Brand / business handles (already pre-filtered but watch for stragglers)
  - Numeric / random-string handles
  - Ambiguous handles where you can't confidently identify both gender AND nationality

When in doubt, EXCLUDE. Better to drop a real match than to include a wrong one.

KEEP examples:
  {keep_examples}

EXCLUDE examples:
{_EXCLUDE_EXAMPLES}

Input usernames (one per line):
{handles_block}

Output a JSON object with a "keep" array of usernames to KEEP, lowercased,
exact match to the input. Example:
{{"keep":["jake_lewis84","ryan.miller22"]}}

Output ONLY the JSON object. No markdown fence, no commentary, no trailing text."""

    # Single provider-agnostic call. Low temp keeps classification stable
    # across runs (a handle should always classify the same way).
    from core.llm import complete as _llm_complete
    raw = _llm_complete(
        prompt,
        api_key=api_key,
        temperature=0.05,
        max_tokens=1500,
        json_mode=True,
        timeout=30,
        raise_on_error=not fail_open,
    )
    if not raw:
        if not fail_open:
            raise RuntimeError(
                "Grok filter call failed or returned an empty response. "
                "Check the API key, network access, and xAI account limits."
            )
        # LLM call failed — resilience: don't drop this batch silently.
        # Return it unchanged so the caller's other guards (caps) still apply.
        return list(batch)

    # Try strict JSON first
    import json as _json
    suggested: list[str] = []
    raw_to_parse = raw
    # Strip ``` code fences if the model wrapped the JSON anyway.
    if raw_to_parse.startswith("```"):
        parts = raw_to_parse.split("```")
        raw_to_parse = parts[1] if len(parts) > 1 else parts[0]
        if raw_to_parse.startswith("json"):
            raw_to_parse = raw_to_parse[4:]
        raw_to_parse = raw_to_parse.strip()

    parsed_ok = False
    try:
        parsed = _json.loads(raw_to_parse)
        if isinstance(parsed, list):
            suggested = [str(x).strip().lstrip("@").lower() for x in parsed]
            parsed_ok = True
        elif isinstance(parsed, dict):
            values = (
                parsed.get("keep")
                or parsed.get("kept")
                or parsed.get("handles")
                or parsed.get("usernames")
                or []
            )
            if isinstance(values, list):
                suggested = [
                    str(x).strip().lstrip("@").lower()
                    for x in values
                ]
                parsed_ok = True
    except (ValueError, _json.JSONDecodeError):
        pass

    if not parsed_ok:
        # Line-parse fallback: strip bullets/dashes/quotes/brackets
        for line in raw.splitlines():
            cleaned = (
                line.strip()
                    .lstrip("-•[],")
                    .rstrip(",[]")
                    .strip()
                    .strip('"')
                    .strip("'")
                    .lstrip("@")
            )
            if cleaned and not cleaned.startswith("#") and not cleaned.startswith("```"):
                suggested.append(cleaned.lower())

    # Anti-hallucination: only return handles that were in our input
    valid_by_lower = {h.lower(): h for h in batch}
    kept = [valid_by_lower[s] for s in suggested if s in valid_by_lower]
    return kept


# ─────────────────────────────────────────────────────────────────────────────
# Re-filter existing scraped_users pool
# ─────────────────────────────────────────────────────────────────────────────

def refilter_pending_pool(source_username: str, api_key: str = None) -> dict:
    """Re-run filter_american_names against existing pending entries in
    scraped_users and mark failures as 'skipped'. Used after tightening
    the filter rules to clean up handles that slipped through under the
    old, looser prompt.

    Returns:
        {'checked': N, 'kept_pending': K, 'newly_skipped': S}

    Does NOT touch entries already marked 'followed', 'failed', or
    'skipped' — only 'pending'. So mass-follow has already done won't
    be undone.
    """
    pending = db.get_scraped_users(
        source_username=source_username, status="pending",
    )
    if not pending:
        return {"checked": 0, "kept_pending": 0, "newly_skipped": 0}

    handles = [p["scraped_username"] for p in pending]
    keep_set = {
        h.lower()
        for h in filter_american_names(
            handles, api_key=api_key, fail_open=False,
        )
    }

    newly_skipped = 0
    for p in pending:
        if p["scraped_username"].lower() not in keep_set:
            db.update_scraped_user_status(p["id"], "skipped")
            newly_skipped += 1

    return {
        "checked": len(pending),
        "kept_pending": len(pending) - newly_skipped,
        "newly_skipped": newly_skipped,
    }


# ─────────────────────────────────────────────────────────────────────────────
# File loading helpers (shared with posting.py)
# ─────────────────────────────────────────────────────────────────────────────

def _load_lines(filename: str) -> list:
    path = os.path.join(CONTENT_DIR, filename)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f
                if line.strip() and not line.strip().startswith("#")]


def _pick_random_image() -> str | None:
    images_dir = os.path.join(CONTENT_DIR, "images")
    if not os.path.isdir(images_dir):
        return None
    candidates = [
        os.path.join(images_dir, f)
        for f in os.listdir(images_dir)
        if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
    ]
    return random.choice(candidates) if candidates else None


# ─────────────────────────────────────────────────────────────────────────────
# AI comment generation
# ─────────────────────────────────────────────────────────────────────────────

def _extract_post_context(bot) -> str:
    """Best-effort scrape of the post text + a few visible comments. The LLM
    uses this to write a contextual reply instead of a generic 🔥. Returns
    empty string on failure — caller falls back to comments.txt."""
    js = """
    function getContext() {
        const result = { post: "", comments: [] };
        const NOISE = new Set([
            'cancel','reply','add a comment','like','share','follow','following',
            'see more','translate','report','copy link','embed'
        ]);

        // Post body — the image post page renders the caption inside an article
        const articles = document.querySelectorAll('article, section[role="presentation"]');
        let bestLen = 0;
        for (const art of articles) {
            const txt = (art.innerText || '').trim();
            if (txt.length > bestLen && !NOISE.has(txt.toLowerCase())) {
                bestLen = txt.length;
                result.post = txt.slice(0, 600);
            }
        }
        // Fallback: long span[dir='auto'] not inside a button
        if (!result.post) {
            const spans = Array.from(document.querySelectorAll('span'))
                .filter(s => !s.closest('[role="button"]') && !s.closest('nav'))
                .map(s => s.textContent.trim())
                .filter(t => t.length > 20 && !NOISE.has(t.toLowerCase()));
            spans.sort((a, b) => b.length - a.length);
            result.post = (spans[0] || "").slice(0, 600);
        }
        // Comments
        const head = result.post.slice(0, 60).toLowerCase();
        const candidates = Array.from(document.querySelectorAll('span'))
            .filter(s => !s.closest('[role="button"]') && !s.closest('nav'))
            .map(s => s.textContent.trim())
            .filter(t =>
                t.length > 5 && t.length < 200 &&
                !NOISE.has(t.toLowerCase()) &&
                !head.includes(t.toLowerCase().slice(0, 30))
            );
        const seen = new Set();
        for (const c of candidates) {
            if (!seen.has(c)) {
                seen.add(c);
                result.comments.push(c);
                if (result.comments.length >= 5) break;
            }
        }
        return JSON.stringify(result);
    }
    return getContext();
    """
    try:
        raw = bot.driver.execute_script(js)
        import json as _json
        data = _json.loads(raw)
        post = (data.get("post") or "").strip()
        comments = data.get("comments", [])
        if not post:
            return ""
        ctx = f"Post: {post}"
        if comments:
            ctx += "\n\nVisible comments:\n" + "\n".join(f"- {c}" for c in comments[:5])
        return ctx
    except Exception as e:
        bot.log.warning(f"[{bot.username}] Context extraction failed: {e}")
        return ""


def _generate_ai_comment(api_key: str, context: str) -> str | None:
    """LA-girl persona reply. Returns None on any error."""
    if not api_key or not context:
        return None
    prompt = (
        "You are a real 22-year-old LA girl leaving a comment on someone's "
        "Instagram post. Mix LA slang and Gen Z vocab naturally — don't force it. "
        "Word bank: lowkey, highkey, no cap, periodt, fr fr, bestie, slay, ate, "
        "it's giving, rent free, understood the assignment, main character, "
        "delulu, rizz, iykyk, era, snatched, bussin, hits different, bet, "
        "real ones know, sending me, not me ___, the way ___, okay but "
        "actually, ngl, W, unhinged. "
        "Emojis to draw from: 💅 ✨ 🔥 😭 💀 🫶 😩 🌸 👀 🤌 😍 💫 . "
        "Rules: 1 sentence max (2 only if it flows naturally). 1-2 emojis "
        "placed naturally in the text. React to something SPECIFIC from the "
        "post — not generic. No hashtags. No quotes around output. Output "
        "ONLY the comment text.\n\n"
        f"{context}\n\nYour comment:"
    )
    from core.llm import complete as _llm_complete
    comment = _llm_complete(
        prompt,
        api_key=api_key,
        temperature=1.1,
        max_tokens=100,
        timeout=25,
    )
    if not comment:
        return None
    comment = comment.strip('"').strip("'")
    # Strip "X or Y" answers — model occasionally returns alternatives
    m = re.match(r"^(.+?)(?:\s+or\s+.+)$", comment, re.IGNORECASE | re.DOTALL)
    if m:
        comment = m.group(1).strip()
    return comment


# ─────────────────────────────────────────────────────────────────────────────
# Outreach comments
# ─────────────────────────────────────────────────────────────────────────────

def run_outreach_comments(bot, already_done_today: int) -> int:
    """Visit a sample of OUTREACH_TARGETS, comment on their most recent post.
    Returns count successfully posted."""
    log = bot.log
    target_count = random.randint(OUTREACH_COMMENTS_MIN, OUTREACH_COMMENTS_MAX)
    remaining = target_count - already_done_today
    if remaining <= 0:
        log.info(f"[{bot.username}] Outreach quota met ({already_done_today})")
        return 0

    if not OUTREACH_TARGETS:
        log.info(f"[{bot.username}] No outreach targets configured")
        return 0

    fallback_comments = _load_lines("comments.txt")
    done = 0
    targets = random.sample(OUTREACH_TARGETS, min(remaining, len(OUTREACH_TARGETS)))

    for target_url in targets:
        if done >= remaining:
            break
        if not db.can_perform(bot.username, "comment"):
            log.info(f"[{bot.username}] Comment cap reached at {done}/{remaining}")
            break

        try:
            post_url = _get_recent_post_url(bot, target_url)
            if not post_url:
                log.warning(f"[{bot.username}] No recent post at {target_url}")
                continue

            ok = _post_comment_on(bot, post_url, GEMINI_API_KEY, fallback_comments)
            if ok:
                done += 1
                log.info(f"[{bot.username}] Comment posted ({done}/{remaining})")

            time.sleep(random.uniform(60, 180))

        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(f"[{bot.username}] Outreach error for {target_url}: {e}")

    return done


def _get_recent_post_url(bot, profile_url: str) -> str | None:
    bot.go(profile_url)
    time.sleep(2)
    try:
        links = bot.driver.find_elements(By.XPATH, '//a[contains(@href,"/p/")]')
        if links:
            return links[0].get_attribute("href")
    except Exception:
        pass
    return None


def _post_comment_on(bot, post_url: str, api_key: str,
                     fallback_comments: list) -> bool:
    """Visit a post URL, write+submit a contextual AI comment. Returns True
    on confirmed submission."""
    log = bot.log
    bot.go(post_url)
    time.sleep(random.uniform(2.5, 4))

    context = _extract_post_context(bot)
    log.info(f"[{bot.username}] Context ({len(context)} chars): {context[:120]}")

    comment_text = None
    if api_key and context:
        comment_text = _generate_ai_comment(api_key, context)
        if comment_text:
            log.info(f"[{bot.username}] AI comment: {comment_text[:80]}")

    if not comment_text:
        comment_text = random.choice(fallback_comments) if fallback_comments else "Love this 🔥"
        log.info(f"[{bot.username}] Fallback comment: {comment_text[:60]}")

    # Find the comment textarea on the post page. IG renders it as a textarea
    # with aria-label="Add a comment…" — trailing ellipsis is a Unicode char.
    textbox = None
    for xpath in [
        '//textarea[@aria-label="Add a comment…"]',
        '//textarea[@aria-label="Add a comment..."]',
        '//textarea[contains(@aria-label, "Add a comment")]',
        '//form//textarea',
    ]:
        try:
            textbox = WebDriverWait(bot.driver, 6).until(
                EC.element_to_be_clickable((By.XPATH, xpath))
            )
            break
        except Exception:
            continue

    if not textbox:
        log.warning(f"[{bot.username}] Comment textbox not found on {post_url}")
        return False

    # Click to expand the textarea (some IG layouts collapse it until focused)
    try:
        textbox.click()
        time.sleep(0.6)
    except Exception:
        pass

    # Optional pic comment (skip — IG web doesn't support image comments
    # anyway, this is a Threads-only feature; PIC_COMMENT_RATIO is read but
    # ignored on IG).
    _ = PIC_COMMENT_RATIO  # silence unused import

    if not bot.paste_text(textbox, comment_text):
        log.warning(f"[{bot.username}] Could not type comment")
        return False

    # Fire input event so Post button enables
    try:
        bot.driver.execute_script("""
            arguments[0].dispatchEvent(new InputEvent('input',
                {bubbles: true, inputType: 'insertText'}));
            arguments[0].dispatchEvent(new Event('change', {bubbles: true}));
        """, textbox)
    except Exception:
        pass

    time.sleep(random.uniform(2, 3.5))

    if bot.dry_run:
        log.info(f"[{bot.username}] DRY_RUN: would submit comment")
        bot._on_action("comment", "skipped", "dry_run")
        return True

    # Click "Post" button next to the textarea
    submitted = _click_comment_post_button(bot, textbox)
    if submitted:
        bot._on_action("comment", "ok", post_url)
        # Cleared a checkpoint after submitting? IG sometimes throws a block
        # right after the Post tap.
        detect_any(bot, raise_on_match=True)

        # Same-page bonus: scrape the visible commenters, filter for American
        # names via Gemini, follow a few of them. Co-locating this with the
        # comment posting means we're already on the right page — no extra
        # navigation, no extra session signal. The function self-gates on the
        # daily follow cap so it can't blow the budget.
        try:
            follow_american_commenters_here(
                bot, post_url, max_count=MAX_AMERICAN_FOLLOWS_PER_POST,
            )
        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(f"[{bot.username}] american-follow follow-up failed: {e}")
    else:
        bot._on_action("comment", "failed", post_url)
    return submitted


# ─────────────────────────────────────────────────────────────────────────────
# Follow American commenters on the currently-loaded post
# ─────────────────────────────────────────────────────────────────────────────

def follow_american_commenters_here(bot, post_url: str,
                                    max_count: int = MAX_AMERICAN_FOLLOWS_PER_POST) -> int:
    """Assumes bot.driver is currently on a post page with the comment panel
    visible. Scrapes commenters, filters for American-sounding handles via
    Gemini, follows up to max_count of them.

    Each follow:
      - re-checks db.can_perform("follow") — daily cap is the hard limit
      - navigates to the commenter's profile via bot.go() (which also runs
        the checkpoint scan, so action blocks halt the chain)
      - clicks Follow + schedules unfollow via follow_queue
      - logs as action='follow' so it counts toward the daily 50/day budget
      - persists to scraped_users so the Target Posts tab reflects history

    Returns count of successful follows.
    """
    log = bot.log

    # Make sure the comment panel is populated. On many IG layouts the
    # comments load on first paint; this defensive click is a no-op then.
    try:
        bot.click_comment_button()
    except Exception:
        pass
    time.sleep(random.uniform(1, 1.8))

    # Scroll the panel once to ensure we have a healthy sample. The scraper
    # only sees what's mounted in the DOM.
    try:
        bot.driver.execute_script("window.scrollBy(0, 600);")
        time.sleep(random.uniform(0.6, 1.2))
    except Exception:
        pass

    # Reuse the canonical scraper from tasks.target_posts so behavior stays
    # consistent between the active-loop background scrape and this
    # same-session bonus follow.
    from tasks.target_posts import _extract_commenters
    pairs = _extract_commenters(bot)
    if not pairs:
        log.info(f"[{bot.username}] No commenters scraped from {post_url}")
        return 0

    handles = [p[0] for p in pairs]
    log.info(f"[{bot.username}] Scraped {len(handles)} commenters from post")

    # Persist the raw scrape — so even if we end up following nothing,
    # the Target Posts tab still shows we harvested commenters from here.
    try:
        db.add_scraped_users(bot.username, post_url, pairs)
    except Exception as e:
        log.debug(f"[{bot.username}] add_scraped_users failed: {e}")

    # Filter via Gemini. On any failure this returns `handles` unchanged
    # and we still cap to max_count below — so the follow volume is bounded
    # regardless of LLM behavior.
    american = filter_american_names(handles)
    log.info(
        f"[{bot.username}] American-likely subset: "
        f"{len(american)} of {len(handles)} — sample: {american[:5]}"
    )

    # Cap + shuffle so different accounts don't all converge on the same
    # commenter ordering (would be a clear cross-account fingerprint).
    candidates = list(american)
    random.shuffle(candidates)
    candidates = candidates[:max_count]

    followed = 0
    for handle in candidates:
        if not db.can_perform(bot.username, "follow"):
            log.info(f"[{bot.username}] American-follow stopped — daily cap reached")
            break

        target = handle.lstrip("@")
        try:
            bot.go(f"{bot.BASE_URL}/{target}/")
            time.sleep(random.uniform(2, 4))

            if bot.dry_run:
                log.info(f"[{bot.username}] DRY_RUN: would follow @{target}")
                bot._on_action("follow", "skipped", f"dry_run:{target}")
                _mark_scraped_followed(bot.username, target, "skipped")
                continue

            if bot.click_follow_on_profile():
                db.add_to_follow_queue(bot.username, [target], UNFOLLOW_AFTER_SECONDS)
                bot._on_action("follow", "ok", f"american_commenter:{target}")
                _mark_scraped_followed(bot.username, target, "followed")
                followed += 1
                log.info(
                    f"[{bot.username}] Followed American commenter @{target} "
                    f"({followed}/{max_count})"
                )
            else:
                bot._on_action("follow", "failed", target)
                _mark_scraped_followed(bot.username, target, "failed")

            # Slightly longer gap than the standard 3s — these follows are
            # back-to-back navigations and look more bot-like at full speed.
            time.sleep(random.uniform(6, 14))

        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                # Already in cooldown — leave remaining candidates as
                # 'pending' so they're still followable later.
                raise
            log.warning(f"[{bot.username}] follow @{target} error: {e}")
            _mark_scraped_followed(bot.username, target, "failed")

    return followed


def _mark_scraped_followed(source_username: str, target_handle: str, status: str):
    """Update mass_follow_status for a scraped_users row matching this
    handle. Best-effort — silently no-ops if the row doesn't exist (we
    only insert after we've scraped, so it should be there)."""
    try:
        rows = db.get_scraped_users(source_username=source_username)
        for r in rows:
            if r["scraped_username"].lower() == target_handle.lower():
                db.update_scraped_user_status(r["id"], status)
                return
    except Exception:
        pass


def _click_comment_post_button(bot, textbox) -> bool:
    """Click the comment submit button. IG renders it as a div role=button
    with text 'Post' next to the textarea. Falls back to pressing Enter
    on the textarea, which IG also accepts."""
    for xpath in [
        '//div[@role="button" and normalize-space(.)="Post"]',
        '//button[@type="submit" and normalize-space()="Post"]',
        '//*[@role="button" and normalize-space(.)="Post"]',
    ]:
        try:
            el = WebDriverWait(bot.driver, 5).until(
                EC.element_to_be_clickable((By.XPATH, xpath))
            )
            bot.smart_click(el)
            time.sleep(2)
            bot.log.info(f"[{bot.username}] Comment submitted via button")
            return True
        except Exception:
            continue

    # Last resort: Enter key
    try:
        ActionChains(bot.driver).move_to_element(textbox).click().send_keys(Keys.RETURN).perform()
        time.sleep(2)
        bot.log.info(f"[{bot.username}] Comment submitted via Enter")
        return True
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Follow tier-1 users
# ─────────────────────────────────────────────────────────────────────────────

def run_follow_batch(bot, tier1_users: list) -> int:
    """Follow up to FOLLOW_BATCH_SIZE handles. Schedules each follow for an
    unfollow UNFOLLOW_AFTER_SECONDS later via follow_queue. Returns count of
    successful follows."""
    log = bot.log
    if not tier1_users:
        return 0

    batch = random.sample(tier1_users, min(FOLLOW_BATCH_SIZE, len(tier1_users)))
    followed = []

    for username in batch:
        if not db.can_perform(bot.username, "follow"):
            log.info(f"[{bot.username}] Follow cap reached at {len(followed)}")
            break

        username = username.lstrip("@")
        try:
            bot.go(f"{bot.BASE_URL}/{username}/")
            time.sleep(random.uniform(1.5, 3))

            if bot.dry_run:
                log.info(f"[{bot.username}] DRY_RUN: would follow @{username}")
                bot._on_action("follow", "skipped", f"dry_run:{username}")
                followed.append(username)
                continue

            if bot.click_follow_on_profile():
                followed.append(username)
                bot._on_action("follow", "ok", username)
                log.info(f"[{bot.username}] Followed @{username}")
            else:
                bot._on_action("follow", "failed", username)
            time.sleep(random.uniform(3, 8))

        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(f"[{bot.username}] Follow error @{username}: {e}")
            bot._on_action("follow", "failed", f"{username}: {e}")

    if followed and not bot.dry_run:
        db.add_to_follow_queue(bot.username, followed, UNFOLLOW_AFTER_SECONDS)
        db.log_action(bot.username, "follow_batch", "ok", f"{len(followed)} users")

    return len(followed)


# ─────────────────────────────────────────────────────────────────────────────
# Unfollow due users
# ─────────────────────────────────────────────────────────────────────────────

def run_due_unfollows(bot) -> int:
    """Unfollow everyone in follow_queue whose unfollow_at has passed.
    Returns count of successful unfollows."""
    log = bot.log
    due = db.get_due_unfollows(bot.username)
    if not due:
        return 0

    log.info(f"[{bot.username}] Unfollowing {len(due)} due account(s)")
    done = 0

    for row in due:
        if not db.can_perform(bot.username, "unfollow"):
            log.info(f"[{bot.username}] Unfollow cap reached at {done}/{len(due)}")
            break

        target = row["target"].lstrip("@")
        try:
            bot.go(f"{bot.BASE_URL}/{target}/")
            time.sleep(random.uniform(1.5, 3))

            if bot.dry_run:
                log.info(f"[{bot.username}] DRY_RUN: would unfollow @{target}")
                bot._on_action("unfollow", "skipped", f"dry_run:{target}")
                done += 1
                continue

            if bot.click_unfollow_on_profile():
                db.mark_unfollowed(row["id"])
                bot._on_action("unfollow", "ok", target)
                done += 1
                log.info(f"[{bot.username}] Unfollowed @{target}")
            else:
                bot._on_action("unfollow", "failed", target)
            time.sleep(random.uniform(2, 5))

        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                raise
            log.warning(f"[{bot.username}] Unfollow error @{target}: {e}")
            bot._on_action("unfollow", "failed", f"{target}: {e}")

    return done


# ─────────────────────────────────────────────────────────────────────────────
# Mass follow runner — consumes scraped_users (manual UI trigger)
# ─────────────────────────────────────────────────────────────────────────────

def run_mass_follow(bot, max_count: int = 25, stop_event=None) -> int:
    """Follow up to max_count pending entries from the scraped_users table.

    Triggered manually from the Target Posts tab in the UI. Respects the
    daily follow cap (50/day) so a single click can never go over budget.
    Marks each scraped row as 'followed' / 'failed' / 'skipped' so the UI
    can show progress.

    Cooperative stop: if `stop_event` (multiprocessing.Event) is set, the
    loop exits at the next candidate boundary AND interrupts the inter-
    follow gap (Event.wait(timeout) returns early when the flag flips).
    The currently-in-flight action finishes — we don't yank Selenium
    mid-click — but we don't start another one.

    Returns count of successful follows.
    """
    log = bot.log

    # Pull in the shared pool first: copy every approved scraped identity
    # that ANY account harvested into this account's pending rows (follow
    # status stays per-account). Gated by config so it can be disabled.
    try:
        import config as _c
        if getattr(_c, "SHARE_SCRAPED_POOL", False):
            synced = db.sync_shared_scraped_pool(bot.username)
            if synced:
                log.info(
                    f"[{bot.username}] Pulled {synced} user(s) from the "
                    f"shared scraped pool"
                )
    except Exception as e:
        log.debug(f"[{bot.username}] shared-pool sync skipped: {e}")

    pending = db.get_scraped_users(
        source_username=bot.username, status="pending", limit=max_count
    )
    if not pending:
        log.info(f"[{bot.username}] Mass follow: no pending scraped users")
        return 0

    log.info(f"[{bot.username}] Mass follow: {len(pending)} candidates queued")
    done = 0

    for row in pending:
        # Cooperative stop check — before doing anything else this iteration
        if stop_event is not None and stop_event.is_set():
            log.info(
                f"[{bot.username}] Mass follow stop requested — "
                f"exiting at {done}/{len(pending)}"
            )
            break

        if not db.can_perform(bot.username, "follow"):
            log.info(f"[{bot.username}] Mass follow paused — daily cap reached at {done}")
            break

        target = (row["scraped_username"] or "").lstrip("@")
        if not target:
            db.update_scraped_user_status(row["id"], "skipped")
            continue

        try:
            bot.go(f"{bot.BASE_URL}/{target}/")
            time.sleep(random.uniform(1.5, 3))

            if bot.dry_run:
                log.info(f"[{bot.username}] DRY_RUN: would mass-follow @{target}")
                db.update_scraped_user_status(row["id"], "skipped")
                done += 1
            elif bot.click_follow_on_profile():
                db.add_to_follow_queue(bot.username, [target], UNFOLLOW_AFTER_SECONDS)
                db.update_scraped_user_status(row["id"], "followed")
                bot._on_action("mass_follow", "ok", target)
                done += 1
                log.info(f"[{bot.username}] Mass-followed @{target} ({done}/{len(pending)})")
            else:
                db.update_scraped_user_status(row["id"], "failed")
                bot._on_action("mass_follow", "failed", target)

            # Inter-follow gap. Use stop_event.wait() so a Stop click during
            # the gap doesn't have to wait the full 18s for the sleep to
            # return — it interrupts within ~0ms.
            gap = random.uniform(8, 18)
            if stop_event is not None:
                if stop_event.wait(gap):
                    log.info(
                        f"[{bot.username}] Mass follow stopped during gap "
                        f"at {done}/{len(pending)}"
                    )
                    break
            else:
                time.sleep(gap)

        except Exception as e:
            from core.bot import CheckpointDetected
            if isinstance(e, CheckpointDetected):
                # Already in cooldown — leave the row as 'pending' so the next
                # mass-follow run picks up where we left off.
                raise
            log.warning(f"[{bot.username}] Mass follow error @{target}: {e}")
            db.update_scraped_user_status(row["id"], "failed")

    return done
