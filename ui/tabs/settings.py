"""
Settings tab — preset save/load + all tunable knobs.

Daily caps are deliberately NOT exposed here — per the brief they're enforced
in the DB and must not be lowered "for testing". DRY_RUN is exposed because
that's the safe-testing escape hatch the brief specifies.
"""
import json
import os

import customtkinter as ctk
from tkinter import filedialog, messagebox

from ui import theme as T
from ui.widgets import Card, IconButton, IntEntry, LabeledEntry, PageHeader


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PRESETS_DIR = os.path.join(ROOT, "presets")
ACTIVE_PRESET = os.path.join(PRESETS_DIR, "active.json")


class SettingsTab(ctk.CTkFrame):
    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        os.makedirs(PRESETS_DIR, exist_ok=True)
        self._build()
        self._load_preset("default")

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        header = PageHeader(
            self, "Settings",
            "Tune cadences, targets, and credentials. "
            "Daily caps are fixed at the DB layer.",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        # ── Preset bar ──
        preset_card = Card(self, title="")
        preset_card.grid(row=1, column=0, sticky="ew",
                         padx=T.PAD_MD, pady=T.PAD_SM)

        ctk.CTkLabel(
            preset_card.body, text="Preset:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))

        self._preset_name = ctk.CTkEntry(
            preset_card.body, width=180, placeholder_text="default",
            fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
        )
        self._preset_name.insert(0, "default")
        self._preset_name.pack(side="left", padx=T.PAD_SM)

        IconButton(
            preset_card.body, text="Save", width=70, variant="accent",
            command=self._save_preset,
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            preset_card.body, text="Load", width=70,
            command=self._pick_and_load,
        ).pack(side="left", padx=T.PAD_XS)

        self._saved_lbl = ctk.CTkLabel(
            preset_card.body, text="",
            text_color=T.STATUS_ACTIVE, font=T.FONT_LABEL,
        )
        self._saved_lbl.pack(side="left", padx=T.PAD_MD)

        # DRY_RUN toggle on the right side of the preset bar
        self._dry_run_var = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(
            preset_card.body, text="DRY RUN",
            variable=self._dry_run_var,
            text_color=T.STATUS_COOLDOWN, font=T.FONT_BODY_BOLD,
            progress_color=T.STATUS_COOLDOWN,
        ).pack(side="right", padx=T.PAD_SM)

        # ── Scrollable settings area, two-column ──
        scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        scroll.grid(row=2, column=0, sticky="nsew",
                    padx=T.PAD_MD, pady=(T.PAD_SM, T.PAD_MD))
        scroll.grid_columnconfigure(0, weight=1)
        scroll.grid_columnconfigure(1, weight=1)

        left  = ctk.CTkFrame(scroll, fg_color="transparent")
        right = ctk.CTkFrame(scroll, fg_color="transparent")
        left.grid (row=0, column=0, sticky="nsew", padx=(0, T.PAD_SM))
        right.grid(row=0, column=1, sticky="nsew", padx=(T.PAD_SM, 0))

        # ── Warmup ──
        warm = Card(left, title="Warmup")
        warm.pack(fill="x", pady=(0, T.PAD_SM))
        self.warmup_duration  = IntEntry(warm.body, "Duration (minutes)", "60")
        self.warmup_duration.pack(fill="x", pady=T.PAD_XS)
        self.warmup_targets   = LabeledEntry(
            warm.body, "Warmup targets (comma-separated @handles)",
            placeholder="bellahadid, emrata", width=280,
        )
        self.warmup_targets.pack(fill="x", pady=T.PAD_XS)
        likes_row = ctk.CTkFrame(warm.body, fg_color="transparent")
        likes_row.pack(fill="x", pady=T.PAD_XS)
        self.warmup_likes_min = IntEntry(likes_row, "Likes/visit MIN", "2", width=100)
        self.warmup_likes_min.pack(side="left", padx=(0, T.PAD_SM))
        self.warmup_likes_max = IntEntry(likes_row, "Likes/visit MAX", "6", width=100)
        self.warmup_likes_max.pack(side="left")
        self.warmup_max_follows = IntEntry(warm.body, "Max follows / warmup session", "8")
        self.warmup_max_follows.pack(fill="x", pady=T.PAD_XS)

        # ── Active loop cadences ──
        active = Card(left, title="Active Loop")
        active.pack(fill="x", pady=T.PAD_SM)
        self.cycle_min = IntEntry(active.body, "Post cycle MIN (minutes)", "180")
        self.cycle_min.pack(fill="x", pady=T.PAD_XS)
        self.cycle_max = IntEntry(active.body, "Post cycle MAX (minutes)", "360")
        self.cycle_max.pack(fill="x", pady=T.PAD_XS)
        comments_row = ctk.CTkFrame(active.body, fg_color="transparent")
        comments_row.pack(fill="x", pady=T.PAD_XS)
        self.comments_min = IntEntry(comments_row, "Comments/cycle MIN", "4", width=100)
        self.comments_min.pack(side="left", padx=(0, T.PAD_SM))
        self.comments_max = IntEntry(comments_row, "Comments/cycle MAX", "6", width=100)
        self.comments_max.pack(side="left")
        scrape_row = ctk.CTkFrame(active.body, fg_color="transparent")
        scrape_row.pack(fill="x", pady=T.PAD_XS)
        self.scrape_min_hours = IntEntry(scrape_row, "Scrape interval MIN (h)", "4", width=100)
        self.scrape_min_hours.pack(side="left", padx=(0, T.PAD_SM))
        self.scrape_max_hours = IntEntry(scrape_row, "Scrape interval MAX (h)", "8", width=100)
        self.scrape_max_hours.pack(side="left")

        # ── Engagement / unfollow ──
        eng = Card(right, title="Engagement")
        eng.pack(fill="x", pady=(0, T.PAD_SM))
        self.follow_batch    = IntEntry(eng.body, "Follow mini-batch size cap", "20")
        self.follow_batch.pack(fill="x", pady=T.PAD_XS)
        self.unfollow_hours  = IntEntry(eng.body, "Unfollow after (hours)", "2")
        self.unfollow_hours.pack(fill="x", pady=T.PAD_XS)
        self.outreach_targets = LabeledEntry(
            eng.body, "Outreach targets (comma-separated @handles)",
            placeholder="bellahadid, emrata", width=280,
        )
        self.outreach_targets.pack(fill="x", pady=T.PAD_XS)

        # ── General ──
        gen = Card(right, title="General")
        gen.pack(fill="x", pady=T.PAD_SM)
        self.batch_size       = IntEntry(gen.body, "Concurrent accounts (batch size)", "15")
        self.batch_size.pack(fill="x", pady=T.PAD_XS)
        self.adspower_api_key = LabeledEntry(gen.body, "AdsPower API Key", width=280)
        self.adspower_api_key.pack(fill="x", pady=T.PAD_XS)
        # The field is named `gemini_key` in code for back-compat with
        # existing presets — the label now reflects the actual provider
        # (xAI / Grok). When saving, we ALSO write it under the new
        # 'grok_key' preset field so newer config readers find it first.
        self.gemini_key       = LabeledEntry(gen.body, "xAI / Grok API Key", width=280)
        self.gemini_key.pack(fill="x", pady=T.PAD_XS)

        # Read-only block showing the daily caps
        caps = Card(right, title="Daily Caps (locked)")
        caps.pack(fill="x", pady=T.PAD_SM)
        from data.db import DAILY_CAPS
        for name, val in DAILY_CAPS.items():
            row = ctk.CTkFrame(caps.body, fg_color="transparent")
            row.pack(fill="x", pady=1)
            ctk.CTkLabel(
                row, text=f"  {name.title()}",
                text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
                anchor="w", width=120,
            ).pack(side="left")
            ctk.CTkLabel(
                row, text=str(val),
                text_color=T.FG_PRIMARY, font=T.FONT_BODY_BOLD, anchor="e",
            ).pack(side="right", padx=T.PAD_MD)
        ctk.CTkLabel(
            caps.body,
            text="Hard-coded in data/db.py — by design.",
            text_color=T.FG_MUTED, font=T.FONT_SMALL, anchor="w",
        ).pack(fill="x", pady=(T.PAD_SM, 0))

    # ──────────────────────────────────────────────────────────────────
    # Preset I/O
    # ──────────────────────────────────────────────────────────────────

    def _to_dict(self) -> dict:
        try:
            import config as _c
            current_llm_key = (
                self.gemini_key.get()
                or getattr(_c, "LLM_API_KEY", "")
                or getattr(_c, "GEMINI_API_KEY", "")
                or ""
            )
        except Exception:
            current_llm_key = self.gemini_key.get()

        return {
            "warmup_duration":     self.warmup_duration.get(),
            "warmup_targets":      self.warmup_targets.get(),
            "warmup_likes_min":    self.warmup_likes_min.get(),
            "warmup_likes_max":    self.warmup_likes_max.get(),
            "warmup_max_follows":  self.warmup_max_follows.get(),
            "cycle_min":           self.cycle_min.get(),
            "cycle_max":           self.cycle_max.get(),
            "comments_min":        self.comments_min.get(),
            "comments_max":        self.comments_max.get(),
            "scrape_min_hours":    self.scrape_min_hours.get(),
            "scrape_max_hours":    self.scrape_max_hours.get(),
            "follow_batch":        self.follow_batch.get(),
            "unfollow_hours":      self.unfollow_hours.get(),
            "outreach_targets":    self.outreach_targets.get(),
            "batch_size":          self.batch_size.get(),
            "adspower_api_key":    self.adspower_api_key.get(),
            # Write the key under BOTH the new and legacy field names so
            # config.py readers find it regardless of which one they
            # check first. Eventually drop gemini_key once nothing in
            # the repo references it.
            "grok_key":            current_llm_key,
            "gemini_key":          current_llm_key,
            "dry_run":             bool(self._dry_run_var.get()),
        }

    def _from_dict(self, d: dict):
        self.warmup_duration.set(d.get("warmup_duration", 60))
        self.warmup_targets.set(d.get("warmup_targets", ""))
        self.warmup_likes_min.set(d.get("warmup_likes_min", 2))
        self.warmup_likes_max.set(d.get("warmup_likes_max", 6))
        self.warmup_max_follows.set(d.get("warmup_max_follows", 8))
        self.cycle_min.set(d.get("cycle_min", 180))
        self.cycle_max.set(d.get("cycle_max", 360))
        self.comments_min.set(d.get("comments_min", 4))
        self.comments_max.set(d.get("comments_max", 6))
        self.scrape_min_hours.set(d.get("scrape_min_hours", 4))
        self.scrape_max_hours.set(d.get("scrape_max_hours", 8))
        self.follow_batch.set(d.get("follow_batch", 20))
        self.unfollow_hours.set(d.get("unfollow_hours", 2))
        self.outreach_targets.set(d.get("outreach_targets", ""))
        self.batch_size.set(d.get("batch_size", 15))
        self.adspower_api_key.set(d.get("adspower_api_key", ""))
        # Prefer the new field; fall back to legacy if preset predates the swap.
        # If the preset is blank, keep any key loaded from .env / process env.
        try:
            import config as _c
            env_llm_key = (
                getattr(_c, "LLM_API_KEY", "")
                or getattr(_c, "GEMINI_API_KEY", "")
                or ""
            )
        except Exception:
            env_llm_key = ""
        self.gemini_key.set(
            d.get("grok_key") or d.get("gemini_key") or env_llm_key
        )
        self._dry_run_var.set(bool(d.get("dry_run", False)))

    def _save_preset(self):
        name = self._preset_name.get().strip() or "default"
        data = self._to_dict()
        path = os.path.join(PRESETS_DIR, f"{name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        # Also write active.json so workers (which import config.py at startup)
        # pick up the latest values.
        with open(ACTIVE_PRESET, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        self._saved_lbl.configure(text=f"✓ Saved '{name}'")
        self.after(3000, lambda: self._saved_lbl.configure(text=""))

    def _pick_and_load(self):
        path = filedialog.askopenfilename(
            initialdir=PRESETS_DIR,
            filetypes=[("JSON", "*.json")],
        )
        if path:
            name = os.path.splitext(os.path.basename(path))[0]
            self._preset_name.delete(0, "end")
            self._preset_name.insert(0, name)
            self._load_preset(name)

    def _load_preset(self, name):
        path = os.path.join(PRESETS_DIR, f"{name}.json")
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                self._from_dict(json.load(f))
        except Exception as e:
            messagebox.showerror("Preset load error", str(e))

    def get_settings(self) -> dict:
        """Called from app.py on Start — also writes active.json so the
        worker child processes import the latest values."""
        data = self._to_dict()
        with open(ACTIVE_PRESET, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return data
