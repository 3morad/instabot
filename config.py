"""
Settings — defaults from .env, overridden by presets/active.json.

active.json is written by the GUI's Save Preset and on Start. Worker child
processes import this module fresh so they always pick up the latest preset
without coordinator → worker IPC for settings.

Daily caps live in data/db.py (DAILY_CAPS) and are NOT exposed here. Per the
brief's non-negotiable safety constraints, caps must not be tunable from a
preset — that would let "for testing" loosen them and trip a ban.
"""
import json
import os

from dotenv import load_dotenv


load_dotenv()


# ─────────────────────────────────────────────────────────────────────────────
# Credentials / endpoints
# ─────────────────────────────────────────────────────────────────────────────

ADSPOWER_URL     = os.getenv("ADSPOWER_URL", "http://local.adspower.net:50325/api/v1")
ADSPOWER_API_KEY = os.getenv("ADSPOWER_API_KEY", "")

# ffmpeg / ffprobe for reel variant generation. Leave as bare names if both
# are on PATH; otherwise set absolute paths in .env (FFMPEG_PATH / FFPROBE_PATH).
FFMPEG_PATH  = os.getenv("FFMPEG_PATH", "ffmpeg")
FFPROBE_PATH = os.getenv("FFPROBE_PATH", "ffprobe")

# LLM key (xAI / Grok backend, see core/llm.py). Multiple env names are
# checked for migration convenience: legacy GEMINI_API_KEY still works,
# but new installs should use GROK_API_KEY or XAI_API_KEY.
LLM_API_KEY = (
    os.getenv("GROK_API_KEY")
    or os.getenv("XAI_API_KEY")
    or os.getenv("GEMINI_API_KEY")  # migration fallback
    or ""
)

# Backward-compat alias. Existing code that does `from config import
# GEMINI_API_KEY` still works after the Grok migration — the symbol
# resolves to the same underlying key. New code should import LLM_API_KEY.
GEMINI_API_KEY = LLM_API_KEY

# DRY_RUN: skip irreversible Selenium actions while still navigating + logging.
# Useful for verifying selectors against a real account without burning caps.
DRY_RUN = os.getenv("DRY_RUN", "false").lower() in ("1", "true", "yes")


# ─────────────────────────────────────────────────────────────────────────────
# Concurrency
# ─────────────────────────────────────────────────────────────────────────────

BATCH_SIZE = 15  # concurrent worker processes (15-40 per the brief)


# ─────────────────────────────────────────────────────────────────────────────
# Warmup
# ─────────────────────────────────────────────────────────────────────────────

WARMUP_DURATION   = 3600   # seconds (1 hour total warmup session)
WARMUP_LIKES_MIN  = 2
WARMUP_LIKES_MAX  = 6
WARMUP_MAX_FOLLOWS = 8

# Per-tick action probabilities during the feed-based warmup loop. These
# are rolled INDEPENDENTLY each scroll tick — so a tick can produce a
# like + a follow + a comment if all three rolls hit. The like_chance
# is also mood-modulated (see tasks/warmup._MOODS). Follow + comment
# chances are global because they're DB-cap-bounded anyway.
#
# Tuned conservatively: at default values a 1-hour warmup produces ~6-10
# follows and ~3-6 AI comments, well under the daily caps. Raise if you
# want more aggressive warmup activity; lower if you're seeing IG
# pre-checkpoint signals.
# Per-tick probability of attempting a follow on the visible post's
# author. Bumped from 0.06 → 0.12 after field testing showed the lower
# rate combined with the early-exit conditions (already-followed, no
# visible author handle, button shape mismatch) was producing zero or
# one follow per warmup session — way fewer than likes/comments at
# similar tick rates. 0.12 lands roughly 1-2 follows per 10 minutes of
# active warmup, well under the daily cap.
WARMUP_FOLLOW_CHANCE  = 0.12
WARMUP_COMMENT_CHANCE = 0.04
# Save is cap-free and not publicly visible, so it's the safest warmup
# action. Realistic users bookmark a small fraction of what they see, not
# only what they like — give it its own per-tick roll so we get save
# events on posts that didn't trigger a like.
WARMUP_SAVE_CHANCE    = 0.05


# ─────────────────────────────────────────────────────────────────────────────
# Active loop cadences
# ─────────────────────────────────────────────────────────────────────────────

# Posting — one image post per cycle; cycle interval randomized in this range.
# IG cap is 5/day, so worst case 5 posts/24h = 1 every ~5h on average. We
# set the floor at ~3.5h to leave headroom.
POST_CYCLE_MIN = 3 * 3600
POST_CYCLE_MAX = 6 * 3600

# Outreach comments per cycle (cap enforced via daily counts; IG cap is 20/day)
OUTREACH_COMMENTS_MIN = 4
OUTREACH_COMMENTS_MAX = 6

# Pic-comment ratio is read for symmetry with the Threads bot but ignored on
# IG (web doesn't support image comments).
PIC_COMMENT_RATIO = 0

# Tier-1 follow batches — cycle, not size. Mini-batches of 1-3 fired every
# 20-50 min in worker.py.
FOLLOW_BATCH_SIZE = 20
UNFOLLOW_AFTER_SECONDS = 2 * 3600  # 2 hours

# Target-post scraping — runs every 4-8h per account.
SCRAPE_INTERVAL_MIN_HOURS = 4
SCRAPE_INTERVAL_MAX_HOURS = 8

# Target-PROFILE scraping (Targets tab → Profiles). After scraping a
# profile's followers modal, the bot also walks the profile's own posts
# and harvests commenters from each — these are highly-relevant, engaged
# users (people who comment on the creator). Set SCRAPE_PROFILE_POSTS=False
# to only scrape the followers list and skip the post walk.
SCRAPE_PROFILE_POSTS = True
# How many of the profile's most-recent posts to open + scrape per visit.
# Kept low so a single profile visit stays human-paced (each post open +
# comment-load + close is ~15-40s). The profile is marked scraped after,
# so the next scheduled visit picks up where caps/time left off.
SCRAPE_PROFILE_MAX_POSTS = 6
# Inter-post gap (seconds) while walking a profile's posts. Wide range so
# the cadence reads like a human browsing, not a scraper hammering.
SCRAPE_PROFILE_POST_GAP_MIN = 12
SCRAPE_PROFILE_POST_GAP_MAX = 35

# ─────────────────────────────────────────────────────────────────────────────
# Reels
# ─────────────────────────────────────────────────────────────────────────────

# Where per-account reel variants are written. Each (reel, account) pair is
# encoded once and cached here.
REEL_VARIANTS_DIR = os.path.join(
    os.path.dirname(__file__), "content", "reel_variants"
)
# Mirror the source reel horizontally for some accounts. Off by default —
# flipping is the strongest hash-breaker but ruins on-screen text/branding.
REEL_ALLOW_HFLIP = False


# Share the scraped-commenter/follower pool across ALL bot accounts. When
# True, each account's Mass Follow draws from the combined pool that any
# account scraped (follow status is still tracked per-account, so no one
# double-follows). When False, an account only follows people IT scraped.
# Note: sharing means accounts converge on overlapping follow targets,
# which is a mild cross-account fingerprint — acceptable when the goal is
# to funnel one curated audience to every account, riskier for stealth.
SHARE_SCRAPED_POOL = True


# ─────────────────────────────────────────────────────────────────────────────
# Discovery mode (read-only feed browse + commenter scrape)
# ─────────────────────────────────────────────────────────────────────────────

# One discovery session = scroll feed for this many seconds, scanning up to
# DISCOVERY_MAX_POSTS_PER_SESSION posts along the way. 30 min × ~20 posts is
# a comfortable browse session length for a real user.
DISCOVERY_SESSION_SECONDS = 30 * 60
DISCOVERY_MAX_POSTS_PER_SESSION = 20

# Probability per scroll tick that we open the topmost visible post to
# scrape its comments. ~35% means roughly 1 in 3 posts gets a scrape during
# a long scroll — natural browsing pattern.
DISCOVERY_SCRAPE_CHANCE = 0.35

# Rest period between consecutive discovery sessions. Worker stays alive
# during rest (keeps the AdsPower browser open — relaunches are expensive)
# but does nothing on IG. Mimics human "checked feed, set phone down" pattern.
DISCOVERY_REST_MIN_MINUTES = 30
DISCOVERY_REST_MAX_MINUTES = 90

# If True, scraped commenters are filtered through Grok's American-likelihood
# check BEFORE persisting to scraped_users. False = save all, filter later
# at mass-follow time. Default True per the user's "scrape the american
# comments" framing — keeps the pool tight.
DISCOVERY_FILTER_AMERICAN = True

# Scroll + dwell tuning for discovery mode. Deliberately slower than the
# mood system in warmup — discovery should look like a person leisurely
# scrolling, not the "fast" mood (500-1000px per tick) which is too aggressive
# for a passive browse session. These numbers favor LONG dwells: most ticks
# scroll a screen of content, then linger 5-15s reading what's in view.
DISCOVERY_SCROLL_MIN_PX = 120
DISCOVERY_SCROLL_MAX_PX = 320
DISCOVERY_GAP_MIN_S     = 3.0   # quick "next post" gap
DISCOVERY_GAP_MAX_S     = 8.0
DISCOVERY_READ_CHANCE   = 0.55  # P(linger longer to "read" what's in view)
DISCOVERY_READ_MIN_S    = 5.0
DISCOVERY_READ_MAX_S    = 18.0

# How many times to scroll the comment panel + click "Load more comments"
# before scraping. 3 passes typically gets ~30-60 comments depending on
# post density.
DISCOVERY_COMMENT_LOAD_PASSES = 3


# ─────────────────────────────────────────────────────────────────────────────
# Identity filter (Grok-backed gate on scraped commenters/followers)
# ─────────────────────────────────────────────────────────────────────────────

# Master switch — applies across discovery scrape, target-post commenter
# scrape, follower-list scrape, and outreach commenter follow. When False,
# every scraped handle goes into scraped_users unfiltered (you can re-filter
# the pool later via the UI button).
FILTER_ENABLED = True

# Gender filter. "male" / "female" / "any". "any" still applies the
# nationality filter — set FILTER_ENABLED=False to disable filtering
# entirely.
FILTER_GENDER = "male"

# Nationality. Only "american" is currently implemented; the prompt looks
# for clearly Anglo-American name patterns. Hispanic/Asian/Eastern-European
# names are excluded regardless of country of residence — the filter is
# about NAME pattern matching, not citizenship.
FILTER_NATIONALITY = "american"

# Local pre-filter blocklist. Handles containing any of these substrings
# (case-insensitive) are dropped before even calling Grok — fast +
# deterministic + saves API calls. Conservative list to avoid false
# positives. Tune in this list rather than in the prompt.
FILTER_BRAND_KEYWORDS = (
    "shop", "store", "official", "company", "agency",
    "studio", "brand", "marketing", "media", "clothing",
    "boutique", "collective", "deals", "promo", "ads",
    "business", "consulting", "services",
)

# Backward-compat alias — older code reads DISCOVERY_FILTER_AMERICAN.
# Tracks FILTER_ENABLED so a single switch controls both names.
DISCOVERY_FILTER_AMERICAN = FILTER_ENABLED


# ─────────────────────────────────────────────────────────────────────────────
# Default target lists (overridden via the GUI's Settings tab)
# ─────────────────────────────────────────────────────────────────────────────

WARMUP_TARGETS = [
    "https://www.instagram.com/bellahadid/",
    "https://www.instagram.com/emrata/",
    "https://www.instagram.com/chrissyteigen/",
    "https://www.instagram.com/iamcardib/",
]

OUTREACH_TARGETS = [
    "https://www.instagram.com/bellahadid/",
    "https://www.instagram.com/emrata/",
]


# ─────────────────────────────────────────────────────────────────────────────
# Preset override — read from presets/active.json if present
# ─────────────────────────────────────────────────────────────────────────────

_active = os.path.join(os.path.dirname(__file__), "presets", "active.json")
if os.path.exists(_active):
    try:
        with open(_active, "r", encoding="utf-8") as _f:
            _s = json.load(_f)

        WARMUP_DURATION    = _s.get("warmup_duration",   WARMUP_DURATION // 60) * 60
        WARMUP_LIKES_MIN   = _s.get("warmup_likes_min",  WARMUP_LIKES_MIN)
        WARMUP_LIKES_MAX   = _s.get("warmup_likes_max",  WARMUP_LIKES_MAX)
        WARMUP_MAX_FOLLOWS = _s.get("warmup_max_follows", WARMUP_MAX_FOLLOWS)

        POST_CYCLE_MIN     = _s.get("cycle_min", POST_CYCLE_MIN // 60) * 60
        POST_CYCLE_MAX     = _s.get("cycle_max", POST_CYCLE_MAX // 60) * 60
        # Defensive: enforce min<=max
        if POST_CYCLE_MIN > POST_CYCLE_MAX:
            POST_CYCLE_MIN, POST_CYCLE_MAX = POST_CYCLE_MAX, POST_CYCLE_MIN

        OUTREACH_COMMENTS_MIN  = _s.get("comments_min", OUTREACH_COMMENTS_MIN)
        OUTREACH_COMMENTS_MAX  = _s.get("comments_max", OUTREACH_COMMENTS_MAX)

        FOLLOW_BATCH_SIZE      = _s.get("follow_batch", FOLLOW_BATCH_SIZE)
        UNFOLLOW_AFTER_SECONDS = _s.get(
            "unfollow_hours", UNFOLLOW_AFTER_SECONDS // 3600
        ) * 3600

        SCRAPE_INTERVAL_MIN_HOURS = _s.get("scrape_min_hours", SCRAPE_INTERVAL_MIN_HOURS)
        SCRAPE_INTERVAL_MAX_HOURS = _s.get("scrape_max_hours", SCRAPE_INTERVAL_MAX_HOURS)

        BATCH_SIZE = _s.get("batch_size", BATCH_SIZE)

        if _s.get("adspower_api_key"):
            ADSPOWER_API_KEY = _s["adspower_api_key"]
        # Prefer the new grok_key field; fall back to legacy gemini_key
        # so presets saved before the Grok migration still work.
        _llm_key = _s.get("grok_key") or _s.get("gemini_key")
        if _llm_key:
            LLM_API_KEY = _llm_key
            GEMINI_API_KEY = _llm_key  # keep alias in sync
        if "dry_run" in _s:
            DRY_RUN = bool(_s["dry_run"])

        _raw_w = [h.strip().lstrip("@") for h in _s.get("warmup_targets", "").split(",") if h.strip()]
        if _raw_w:
            WARMUP_TARGETS = [
                h if h.startswith("http") else f"https://www.instagram.com/{h}/"
                for h in _raw_w
            ]

        _raw_o = [h.strip().lstrip("@") for h in _s.get("outreach_targets", "").split(",") if h.strip()]
        if _raw_o:
            OUTREACH_TARGETS = [
                h if h.startswith("http") else f"https://www.instagram.com/{h}/"
                for h in _raw_o
            ]
    except Exception:
        # Don't let a bad preset crash imports — fall back to the defaults.
        pass
