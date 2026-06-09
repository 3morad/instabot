"""
Per-account reel variant generation.

Posting the SAME reel to N accounts gets the copies clustered (or flagged) as
duplicate content — Instagram fingerprints reels perceptually (video frame
hash + audio fingerprint), not by file md5 or metadata. So scrubbing tags
isn't enough; each copy has to be perceptually distinct.

This module re-encodes a source reel into a unique variant per account by
applying a small, randomized-but-watchable transform chain via ffmpeg:

  video:  centred crop+zoom (1-4%), brightness/contrast/saturation/hue nudge,
          tiny speed change, optional horizontal flip, head/tail trim
  audio:  tempo nudge (kept in A/V sync with the video speed) + volume nudge
          + optional slight pitch shift
  file:   full re-encode (new CRF) so the byte stream is new, source metadata
          stripped, fresh random creation_time / encoder tags

The transform is seeded off the account name, so a given account always gets
*its own* consistent look, but two accounts get visibly different outputs.
Results are cached by (source identity, account, transform params) so we only
encode once per (reel, account).

ffmpeg / ffprobe must be on PATH (or set FFMPEG_PATH / FFPROBE_PATH in config).
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
from datetime import datetime, timedelta


# ─────────────────────────────────────────────────────────────────────────────
# Config resolution (lazy so this module imports without config side effects)
# ─────────────────────────────────────────────────────────────────────────────

def _cfg(name: str, default):
    try:
        import config as _c
        return getattr(_c, name, default)
    except Exception:
        return default


def _ffmpeg() -> str:
    return _cfg("FFMPEG_PATH", "ffmpeg")


def _ffprobe() -> str:
    return _cfg("FFPROBE_PATH", "ffprobe")


def _variants_dir() -> str:
    d = _cfg(
        "REEL_VARIANTS_DIR",
        os.path.join(os.path.dirname(__file__), "..", "content", "reel_variants"),
    )
    os.makedirs(d, exist_ok=True)
    return d


# ─────────────────────────────────────────────────────────────────────────────
# Probing
# ─────────────────────────────────────────────────────────────────────────────

def probe(path: str) -> dict:
    """Return {'width','height','duration'} for a video via ffprobe.

    Falls back to sane reel defaults (1080x1920) if probing fails so the
    caller can still produce *a* variant rather than crashing.
    """
    info = {"width": 1080, "height": 1920, "duration": 0.0}
    try:
        out = subprocess.run(
            [
                _ffprobe(), "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json", path,
            ],
            capture_output=True, text=True, timeout=60,
        )
        data = json.loads(out.stdout or "{}")
        streams = data.get("streams") or []
        if streams:
            if streams[0].get("width"):
                info["width"] = int(streams[0]["width"])
            if streams[0].get("height"):
                info["height"] = int(streams[0]["height"])
        dur = (data.get("format") or {}).get("duration")
        if dur:
            info["duration"] = float(dur)
    except Exception:
        pass
    return info


def has_audio(path: str) -> bool:
    """True if the file has at least one audio stream (so we don't apply
    audio filters / -c:a to a silent video and error out)."""
    try:
        out = subprocess.run(
            [
                _ffprobe(), "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=index",
                "-of", "csv=p=0", path,
            ],
            capture_output=True, text=True, timeout=30,
        )
        return bool((out.stdout or "").strip())
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Transform parameter selection (deterministic per account)
# ─────────────────────────────────────────────────────────────────────────────

def _source_identity(path: str) -> str:
    """Cheap stable identity for a source file: name + size + mtime. Avoids
    hashing large video bytes while still changing if the file is replaced."""
    try:
        st = os.stat(path)
        return f"{os.path.basename(path)}:{st.st_size}:{int(st.st_mtime)}"
    except Exception:
        return os.path.basename(path)


def _params_for(account: str, src_identity: str, allow_hflip: bool) -> dict:
    """Pick a transform set seeded off (account, source) so each account gets
    a distinct-but-stable variant. Ranges are deliberately subtle — enough to
    move the perceptual + audio hash without making the reel look edited."""
    rng = random.Random(f"reelvar:{account}:{src_identity}")
    return {
        "crop_frac":  round(rng.uniform(0.02, 0.05), 4),    # 2-5% zoom-in
        # Crop-window PAN: where inside the available margin the cropped
        # region sits (0=top/left, 1=bottom/right). Different per account so
        # each gets genuinely different framing — this is what separates the
        # perceptual hash even on flat/uniform footage, not just a centred
        # zoom (which collapses to the same hash across accounts).
        "crop_ox":    round(rng.uniform(0.0, 1.0), 4),
        "crop_oy":    round(rng.uniform(0.0, 1.0), 4),
        "brightness": round(rng.uniform(-0.04, 0.04), 4),
        "contrast":   round(rng.uniform(0.95, 1.05), 4),
        "saturation": round(rng.uniform(0.93, 1.07), 4),
        "hue":        round(rng.uniform(-6.0, 6.0), 2),      # degrees
        "speed":      round(rng.uniform(0.96, 1.04), 4),
        "volume":     round(rng.uniform(0.93, 1.06), 4),
        "pitch":      round(rng.uniform(0.99, 1.01), 4),     # subtle
        "hflip":      bool(allow_hflip and rng.random() < 0.5),
        "trim_head":  round(rng.uniform(0.0, 0.20), 3),      # seconds shaved
        "trim_tail":  round(rng.uniform(0.0, 0.20), 3),
        "crf":        rng.randint(20, 26),
    }


def _build_filters(p: dict, w: int, h: int, audio: bool):
    """Return (video_filter, audio_filter | None) strings for ffmpeg -vf/-af."""
    cf = p["crop_frac"]
    cw = max(2, int(round(w * (1.0 - cf))) // 2 * 2)   # keep even dims
    ch = max(2, int(round(h * (1.0 - cf))) // 2 * 2)
    # Pan the crop window within the leftover margin (per-account offset).
    ox = int(round((w - cw) * p.get("crop_ox", 0.5)))
    oy = int(round((h - ch) * p.get("crop_oy", 0.5)))
    vf = (
        f"crop={cw}:{ch}:{ox}:{oy},"
        f"scale={w}:{h},"
        f"eq=brightness={p['brightness']}:contrast={p['contrast']}:"
        f"saturation={p['saturation']},"
        f"hue=h={p['hue']},"
        f"setpts={round(1.0/p['speed'], 6)}*PTS"
    )
    if p["hflip"]:
        vf += ",hflip"

    af = None
    if audio:
        # Pitch via asetrate (then resample back), tempo to keep A/V synced
        # with the video setpts, plus a small volume nudge.
        af = (
            f"asetrate=44100*{p['pitch']},aresample=44100,"
            f"atempo={round(p['speed'] / p['pitch'], 6)},"
            f"volume={p['volume']}"
        )
    return vf, af


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def make_account_variant(source_path: str, account: str,
                         out_dir: str = None, allow_hflip: bool = None,
                         force: bool = False, log=None) -> str:
    """Produce (or return cached) a perceptually-unique variant of
    `source_path` for `account`. Returns the absolute path to the variant.

    Raises FileNotFoundError if the source is missing, RuntimeError if the
    ffmpeg encode fails.
    """
    def _say(msg):
        if log:
            log.info(msg)

    if not source_path or not os.path.isfile(source_path):
        raise FileNotFoundError(f"Reel source not found: {source_path}")

    if allow_hflip is None:
        allow_hflip = bool(_cfg("REEL_ALLOW_HFLIP", False))
    out_dir = out_dir or _variants_dir()
    os.makedirs(out_dir, exist_ok=True)

    src_id = _source_identity(source_path)
    p = _params_for(account, src_id, allow_hflip)

    # Cache key folds in the source identity + account + the exact params, so
    # replacing the source or changing the recipe invalidates the cache.
    key = hashlib.sha1(
        f"{src_id}|{account}|{json.dumps(p, sort_keys=True)}".encode("utf-8")
    ).hexdigest()[:10]
    stem = os.path.splitext(os.path.basename(source_path))[0]
    safe_acct = "".join(c for c in account if c.isalnum() or c in "._-") or "acct"
    out_path = os.path.join(out_dir, f"{stem}__{safe_acct}__{key}.mp4")

    if os.path.isfile(out_path) and not force:
        _say(f"[reel-variant] cache hit for @{account}: {os.path.basename(out_path)}")
        return out_path

    # (status log emitted just before the encode, below)

    meta = probe(source_path)
    w = meta["width"] // 2 * 2 or 1080
    h = meta["height"] // 2 * 2 or 1920
    dur = meta["duration"]
    audio = has_audio(source_path)
    vf, af = _build_filters(p, w, h, audio)

    # Fresh, plausible creation time (random within the last ~30 days) and
    # random encoder/title tags so container metadata differs per account.
    rng = random.Random(key)
    created = (datetime.utcnow() - timedelta(
        days=rng.randint(0, 30), hours=rng.randint(0, 23),
        minutes=rng.randint(0, 59),
    )).strftime("%Y-%m-%dT%H:%M:%S")

    cmd = [_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error"]
    # Head trim via input seek (fast + frame-accurate enough for a fraction
    # of a second).
    if p["trim_head"] > 0:
        cmd += ["-ss", str(p["trim_head"])]
    cmd += ["-i", source_path]
    # Tail trim: cap duration to (dur - head - tail) when we know the duration.
    if dur and (p["trim_head"] + p["trim_tail"]) < dur:
        cmd += ["-t", str(round(dur - p["trim_head"] - p["trim_tail"], 3))]

    cmd += ["-vf", vf]
    if af:
        cmd += ["-af", af]

    cmd += [
        "-map_metadata", "-1",
        "-metadata", f"creation_time={created}",
        "-metadata", f"title={rng.randint(10**6, 10**7)}",
        "-metadata", f"encoder=Lavf{rng.randint(58, 61)}.{rng.randint(0, 99)}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(p["crf"]),
        "-pix_fmt", "yuv420p",
    ]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", f"{rng.choice([96, 112, 128, 160])}k"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", out_path]

    _say(f"[reel-variant] encoding for @{account} -> {os.path.basename(out_path)}")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as e:
        raise RuntimeError(f"ffmpeg invocation failed: {e}")
    if res.returncode != 0 or not os.path.isfile(out_path):
        raise RuntimeError(
            f"ffmpeg encode failed (rc={res.returncode}): "
            f"{(res.stderr or '')[:400]}"
        )
    return out_path


# ─────────────────────────────────────────────────────────────────────────────
# CLI test: python -m media.video_variants <source.mp4> <acct1> [acct2 ...]
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    if len(sys.argv) < 3:
        print("usage: python -m media.video_variants <source.mp4> <acct1> [acct2 ...]")
        raise SystemExit(2)

    src = sys.argv[1]
    accounts = sys.argv[2:]
    print(f"source: {src}")
    print(f"probe : {probe(src)}  audio={has_audio(src)}")
    for acct in accounts:
        try:
            out = make_account_variant(src, acct, force=True)
            size = os.path.getsize(out)
            print(f"  @{acct:12s} -> {out}  ({size/1_000_000:.2f} MB)")
        except Exception as e:
            print(f"  @{acct:12s} FAILED: {e}")
