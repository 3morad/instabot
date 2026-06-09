# InstaBot

Multi-account Instagram automation that drives real Chrome profiles through
[AdsPower](https://www.adspower.com/), with a CustomTkinter dashboard, an
LLM-backed content/comment generator, per-account reel variant generation,
and a SQLite-backed daily-cap + cooldown system designed to keep accounts
under Instagram's checkpoint thresholds.

The bot does NOT use the Instagram Graph API. Each account is a logged-in
session inside its own AdsPower fingerprint, driven by Selenium attached to
that profile's Chrome instance.

---

## What it does

| Phase | What happens |
|---|---|
| **Warmup** | Feed-based scroll session — likes, AI comments, follows, and saves rolled independently each tick with mood-modulated cadence. Looks like a person, not a script. |
| **Posting** | Picks an image from the account's media folder (or shared `content/images/`), seeds Grok with a vibe line, generates a caption in the configured persona, and ships it via the IG web composer. Cap-bounded (≤5/day). |
| **Reels** | Re-encodes the source `.mp4` into a per-account variant (crop pan + zoom, eq nudges, speed/pitch shifts, fresh metadata) so the same reel posted to 5 accounts isn't fingerprinted as the same content. Caption is generated per account. Upload is via the **Inssist** browser extension (web IG can't post reels). |
| **Outreach comments** | Drops Grok-written comments on configured target posts. Caps + jitter enforced. |
| **Mass follow** | Pulls handles from the scraped-commenters pool (optionally shared across all accounts) and follows in mini-batches. Auto-unfollows after a configurable window so the follow ratio stays clean. |
| **Target scraping** | Two modes: scrape commenters off a list of target posts, or walk a target profile's followers modal + N most-recent posts and harvest commenters from each. Optional Grok filter for likely-American-name commenters. |
| **Discovery** | Read-only "browse the feed" session that scrapes commenters off random posts as it scrolls. Same filter applies. |
| **DMs** | Templated outreach DMs to scraped users, cap-bounded. |
| **Checkpoint handling** | A central checkpoint scanner pauses the worker and surfaces the account in the UI the moment IG shows an action-block, login prompt, or 2FA wall. |

All of this is gated by **daily caps in the DB** that you cannot tune from
the UI — per the safety brief, caps must not be lowerable "for testing".
`DRY_RUN=true` is the safe-testing escape hatch.

---

## Requirements

- **Windows** (the bot is developed and tested on Windows; the file paths,
  AdsPower client, and Inssist extension all assume it). Linux/Mac may work
  for the headless parts but the reel posting flow won't.
- **Python 3.9 or newer** (3.9 is the floor; `from __future__ import
  annotations` is used throughout so newer-syntax type hints work).
- **AdsPower desktop app** installed, running, and with API access enabled
  (Settings → API).
- One AdsPower profile **per Instagram account**, with the account already
  logged in inside that profile. The bot does not handle login.
- **ffmpeg + ffprobe** on `PATH` (only required if you use Reels). Test with
  `ffmpeg -version` in PowerShell.
- A **Grok / xAI API key** (https://console.x.ai/) for AI captions, AI
  comments, and the name filter. The bot will still run without one — it
  falls back to seed lines verbatim — but the persona dries up fast.
- (Optional) The **Inssist** browser extension installed in each AdsPower
  profile, only if you want to post reels.

---

## Setup

### 1. Clone + install

```powershell
git clone https://github.com/3morad/instabot.git
cd instabot
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Configure credentials

Copy the template and fill it in:

```powershell
copy .env.example .env
notepad .env
```

Fields:

| Key | Where to get it | Required? |
|---|---|---|
| `ADSPOWER_URL` | Default `http://local.adspower.net:50325/api/v1` works for almost everyone. Only change if AdsPower's REST port has moved. | Yes |
| `ADSPOWER_API_KEY` | AdsPower app → Settings → API → copy the key. | Yes |
| `GROK_API_KEY` (or `XAI_API_KEY`) | https://console.x.ai/ → API Keys. | Recommended |
| `GEMINI_API_KEY` | Legacy fallback. Leave blank for new installs. | No |
| `FFMPEG_PATH` / `FFPROBE_PATH` | Leave as `ffmpeg` / `ffprobe` if both are on PATH. Otherwise paste absolute paths. | Only for Reels |
| `DRY_RUN` | `true` = navigate + log but skip all irreversible IG actions. Flip to `false` once you're confident. | Yes (start with `true`) |

The same credentials can also be set in the **Settings tab** of the GUI —
those values are written to `presets/active.json` and override `.env` at
runtime, so the GUI is the friendlier place to manage them long-term.

### 3. Register your AdsPower profiles

Each Instagram account = one row in `accounts.txt`:

```powershell
copy accounts.example.txt accounts.txt
notepad accounts.txt
```

Format:

```
username,adspower_id,media_folder,follow_list
ladyofla,k1dcxqdl,,
laurasunshine,k1dcyft6,D:\reels\laura\images,bellahadid,emrata
```

- `username` — IG handle without `@`.
- `adspower_id` — the profile ID shown in the AdsPower app.
- `media_folder` — (optional) absolute path to an image folder for this
  account. Empty = fall back to `content/images/`.
- `follow_list` — (optional) comma-separated handles seeded into this
  account's priority-follow queue.

`accounts.txt` is **gitignored** so your real profile IDs stay local.

### 4. Add your seed content

The repo ships with starter `content/*.txt` files; replace them with your
own. Lines starting with `#` and lines containing template language ("add
your", "one per line", etc.) are filtered out — see
`tasks/posting.py:_PLACEHOLDER_MARKERS` for the exact list, so your real
seed lines don't accidentally trip the filter.

| File | What it's used for |
|---|---|
| `content/captions.txt` | Vibe seeds for AI post captions. One line per seed. |
| `content/comments.txt` | Vibe seeds for AI outreach comments. |
| `content/dm_messages.txt` | DM templates for the DM campaign. |
| `content/bios.txt` | Bio variants for the Bio Generator tab. (Gitignored — yours.) |
| `content/tier1_users.txt` | Handles that get force-followed during warmup. |
| `content/reel_hashtags.txt` | (Optional) Hashtag bank for reel captions. Falls back to a built-in list if missing. |
| `content/images/` | Shared image pool. Used when an account has no `media_folder` set. |

### 5. Run

GUI (default):

```powershell
python main.py
```

Headless:

```powershell
python main.py --no-ui                 # run the full coordinator
python main.py --single ladyofla k1dcxqdl   # single account, single worker
python main.py --status                # print account states from the DB
```

---

## The dashboard at a glance

The GUI is a CustomTkinter app with the following tabs:

- **Dashboard** — per-account state, today's counts, last action, kill switch.
- **Accounts** — register / edit / remove accounts without touching the file.
- **Targets** — paste IG post URLs (for commenter scraping) or profile URLs
  (followers modal + per-post commenter walk).
- **Follow Lists** — manage the priority-follow queue.
- **DM Campaign** — load handles + template, fire scheduled DMs.
- **Bio Generator** — Grok-backed bio rewriter for variant testing.
- **Logs** — live tail of `logs/<USERNAME>.log` for every active worker.
- **Settings** — every tunable knob (cadences, target lists, credentials,
  DRY_RUN). Save / load named presets. Daily caps are NOT exposed here on
  purpose.

---

## Reels — the per-account variant pipeline

Posting the same reel to N accounts gets clustered (or flagged) as
duplicate content. Instagram fingerprints reels perceptually (frame hash +
audio fingerprint), not by file md5 or container metadata, so just
scrubbing tags is not enough.

`media/video_variants.py` re-encodes the source into a per-account variant
via ffmpeg, seeded off the account name so each account always gets *its
own* consistent look but two accounts get visibly different outputs:

- centred crop + pan + zoom (1-5%)
- brightness / contrast / saturation / hue nudges
- small speed change (kept A/V-synced via `atempo`)
- optional horizontal flip (off by default — strongest hash-breaker but
  ruins on-screen text)
- head/tail trim (0-0.2s)
- fresh creation_time / encoder / title tags, source metadata stripped

Outputs are cached by `(source identity, account, transform params)` so
each (reel, account) pair is encoded once. CLI smoke test:

```powershell
python -m media.video_variants D:\path\to\reel.mp4 acct1 acct2
```

Uploads themselves go through the **Inssist** browser extension because
the regular IG web composer can't post reels. The selectors for that flow
are not yet wired (see `tasks/reels.py`'s docstring for what's pending).

---

## Safety / honesty notes

- **Account bans are a real risk.** This bot puts a lot of effort into
  realistic pacing (mood-modulated dwell, independent action rolls,
  warm-up before active loop, checkpoint-aware retries), but Instagram's
  anti-abuse stack is updated constantly. Start with small batches, leave
  `DRY_RUN=true` until you're confident the selectors still resolve on
  your accounts, and watch the logs.
- **The reel variant pipeline beats cheap frame and audio hashes** (PDQ
  / aHash) by a comfortable margin in testing. It does NOT beat
  learned-embedding fingerprints (e.g. SSCD) — the only thing that does
  is genuinely different source clips.
- **No 2FA / login automation.** The bot expects each account to already
  be logged in inside its AdsPower profile. If IG signs the account out,
  log it back in manually inside AdsPower; the bot will resume on the
  next tick.
- **Daily caps live in `data/db.py:DAILY_CAPS`** and are intentionally
  not editable from the GUI. Edit the source if you really need to
  change them and you understand what you're doing.

---

## Project layout

```
core/        InstagramBot (Selenium wrapper), Grok client, checkpoint logic
browser/     AdsPower API client (start/stop/attach)
tasks/       warmup, posting, reels, outreach, dm, scrape, discovery
media/       Per-account reel variant generation (ffmpeg)
data/        SQLite schema + queries, daily-cap enforcement
ui/          CustomTkinter app + tabs
content/     Seed text + image pools (most files are starter content)
presets/     Named tunable-knob bundles, active.json is the live one
logs/        Per-account log files (gitignored, created at runtime)
worker.py    One-account worker process
coordinator.py  Spawns + supervises N workers
main.py      CLI entry point (GUI by default)
```

---

## License

Private project. No license granted for redistribution.
