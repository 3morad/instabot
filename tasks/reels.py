"""
Reel posting via the Inssist web client (Instagram web can't upload reels;
Inssist, a browser-extension IG client, can).

This module owns two things:
  1. generate_reel_caption()  — AI caption in the account persona (DONE)
  2. post_reel()              — drive the Inssist compose flow (PENDING: a
     few selectors + the extension URL still needed, see post_reel docstring)

Per-account de-duplication: the actual file uploaded is NOT the raw source
reel — it's a per-account variant from media.video_variants.make_account_variant,
so the same source posted to N accounts is byte-, duration-, and
perceptually-distinct. See that module for the why (PDQ / TMK+PDQF / SSCD).
"""
from __future__ import annotations

import os
import random


CONTENT_DIR = os.path.join(os.path.dirname(__file__), "..", "content")

# Placeholder markers (shared convention with posting.py) so seed files'
# instructional lines never get posted verbatim.
_PLACEHOLDER_MARKERS = (
    "add your", "replace with", "delete this", "one per line",
)


def _load_lines(filename: str) -> list:
    path = os.path.join(CONTENT_DIR, filename)
    if not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if any(m in line.lower() for m in _PLACEHOLDER_MARKERS):
                continue
            out.append(line)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# AI caption generation (LA-girl persona, reel-tuned)
# ─────────────────────────────────────────────────────────────────────────────

def generate_reel_caption(api_key: str = None, seed: str = None,
                          hashtags: int = 3) -> str:
    """Return an AI reel caption in the LA-girl persona.

    - `seed`: optional vibe line to riff on (defaults to a random line from
      content/captions.txt, else a generic prompt).
    - `hashtags`: how many niche hashtags to append (0 = none). Reels lean on
      hashtags for reach more than feed posts do.

    Per-account variety: callers should generate a FRESH caption per account
    (don't reuse one string across accounts — identical captions are their own
    weak duplicate signal). Returns "" only if the LLM is unreachable AND no
    seed is available.
    """
    from core.llm import complete as _llm_complete

    if api_key is None:
        try:
            import config as _c
            api_key = getattr(_c, "LLM_API_KEY", "") or getattr(_c, "GEMINI_API_KEY", "")
        except Exception:
            api_key = ""

    if seed is None:
        examples = _load_lines("captions.txt")
        seed = random.choice(examples) if examples else ""

    prompt = (
        "You write short Instagram REEL captions for a flirty, confident "
        "22-year-old LA girl. Sound like a real person, mix LA slang + Gen Z "
        "naturally (don't force every word). Word bank: lowkey, highkey, no "
        "cap, fr fr, bestie, slay, ate, it's giving, main character, era, "
        "iykyk, hits different, W, ngl, the way ___, not me ___. "
        "1-2 short lines, a hook feel, 1-2 emojis placed naturally. No quotes "
        "around the output. Output ONLY the caption text (no hashtags — those "
        "are added separately).\n\n"
        + (f'Vibe to riff on (don\'t copy): "{seed}"\n\n' if seed else "")
        + "Caption:"
    )

    text = _llm_complete(
        prompt, api_key=api_key, temperature=1.05, max_tokens=90, timeout=20,
    )
    caption = (text or "").strip().strip('"').strip("'")
    if not caption:
        caption = seed or "✨"

    if hashtags > 0:
        tags = _pick_hashtags(hashtags)
        if tags:
            caption = f"{caption}\n\n{' '.join(tags)}"
    return caption


# A small default hashtag bank; can be moved to content/reel_hashtags.txt
# later if you want to tune per-niche without touching code.
_DEFAULT_HASHTAGS = [
    "#reels", "#explore", "#explorepage", "#fyp", "#viral", "#trending",
    "#instagood", "#reelsinstagram", "#lainfluencer", "#lalife", "#model",
    "#ootd", "#aesthetic", "#vibes", "#girl", "#foryou",
]


def _pick_hashtags(n: int) -> list:
    pool = _load_lines("reel_hashtags.txt") or _DEFAULT_HASHTAGS
    n = max(0, min(n, len(pool)))
    return random.sample(pool, n) if n else []


# ─────────────────────────────────────────────────────────────────────────────
# Reel posting flow — PENDING selectors (see below)
# ─────────────────────────────────────────────────────────────────────────────

def post_reel(bot, source_reel: str, caption: str = None) -> bool:
    """Post `source_reel` as a reel on bot's account via the Inssist client.

    NOT YET WIRED — blocked on three things the web version can't infer:

      1. INSSIST ENTRY: clicking a browser-toolbar extension icon is outside
         the page DOM, so Selenium can't click it. We instead navigate the
         driver straight to Inssist's extension URL
         (chrome-extension://<EXTENSION_ID>/...). Need that URL.
      2. FILE PICKER: if Inssist's "select reel" step uses a normal
         <input type="file">, we send_keys the variant path to it (works
         headless, no native dialog). If it pops a native OS dialog with no
         input element, Selenium can't drive it. Need to confirm which.
      3. CAPTION BOX + PUBLISH BUTTON selectors.

    What this WILL do once wired (the shape is settled):
      - build a per-account variant with make_account_variant(source_reel, …)
      - go to the Inssist URL → click New post (svg[aria-label="New post"])
        → click the Reel option (div containing text "Reel")
        → send_keys variant path into the file <input>
        → type caption → click Publish
    """
    raise NotImplementedError(
        "post_reel flow pending Inssist extension URL + file-input/caption/"
        "publish selectors — see docstring."
    )
