"""
DM Campaign tab — manage message templates and trigger mass DM runs.

Layout:
  - Top: account selector + cap usage tiles (sent today, eligible pool)
  - Middle (left): message template editor (loaded from content/dm_messages.txt)
  - Middle (right): SAFETY WARNINGS panel (this is the highest-ban-risk action)
  - Bottom: Run Mass DM button (capped) + Export DM history

Mass DM sends to scraped_users where:
  - source_username = selected account
  - mass_follow_status = 'followed'  (we must follow them first)
  - dm_status = 'pending'            (haven't DM'd yet)

The user picks the account, edits/reviews their message templates, then
clicks Run Mass DM. A one-shot worker process opens that account's
browser and starts sending. Cap defaults to 10 per run, hard-limited to
db.DAILY_CAPS['dm'] (15) by the underlying task.
"""
from __future__ import annotations

import multiprocessing
import os

import customtkinter as ctk
from tkinter import messagebox

import data.db as db
from ui import theme as T
from ui.widgets import Card, IconButton, PageHeader, StatTile


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DM_TEMPLATES_FILE = os.path.join(ROOT, "content", "dm_messages.txt")

# Default per-run send count. The underlying task respects the daily cap
# (15) regardless of what's passed here, so this is a "max per click",
# not a "max ever". 10 is a comfortable single-session number that won't
# exhaust the daily budget in one go.
DM_PER_RUN_DEFAULT = 10


class DMCampaignTab(ctk.CTkFrame):
    REFRESH_MS = 3000

    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        self._selected_username: str | None = None
        self._build()
        # Defer everything that touches DB or disk so the main window
        # paints first. All tabs share the UI thread on startup, and
        # synchronous I/O here was contributing to the visible freeze.
        self.after(100, self._refresh_account_list)
        self.after(140, self._load_templates_from_file)
        self.after(200, self._start_refresh)

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        header = PageHeader(
            self, "DM Campaign",
            "Send templated DMs to followed scraped users — high-ban-risk, "
            "use with care",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        # ── Account selector + stat tiles ──────────────────────────────
        bar = Card(self, title="")
        bar.grid(row=1, column=0, sticky="ew",
                 padx=T.PAD_MD, pady=T.PAD_SM)
        ctk.CTkLabel(
            bar.body, text="Account:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))
        self._account_menu = ctk.CTkOptionMenu(
            bar.body, values=["(none)"], width=220,
            command=self._switch_account,
            fg_color=T.BG_INPUT, button_color=T.BG_CARD_2,
            button_hover_color=T.BORDER_FOCUS, text_color=T.FG_PRIMARY,
        )
        self._account_menu.pack(side="left")
        IconButton(
            bar.body, text="↻", width=32,
            command=self._refresh_account_list,
        ).pack(side="left", padx=T.PAD_SM)

        # Stat tiles. Order: total followed (DM pool), pending (still to
        # DM), sent today (against daily cap), sent total.
        stats = ctk.CTkFrame(bar.body, fg_color="transparent")
        stats.pack(side="right")
        self._stat_pool = StatTile(stats, "Pool", "0", width=110, height=70)
        self._stat_pending = StatTile(stats, "Pending", "0", width=110, height=70,
                                       value_color=T.STATUS_COOLDOWN)
        self._stat_sent_today = StatTile(
            stats, "Sent today", f"0 / {db.DAILY_CAPS['dm']}",
            width=130, height=70, value_color=T.STATUS_ACTIVE,
        )
        self._stat_sent_total = StatTile(stats, "Sent total", "0", width=110,
                                          height=70, value_color=T.STATUS_ACTIVE)
        for w in (self._stat_pool, self._stat_pending,
                  self._stat_sent_today, self._stat_sent_total):
            w.pack(side="left", padx=T.PAD_XS)

        # ── Safety warnings — prominent, top of body ───────────────────
        warning_card = ctk.CTkFrame(
            self, fg_color="#3a1a1a", corner_radius=T.RADIUS_MD,
            border_width=1, border_color=T.STATUS_ERROR,
        )
        warning_card.grid(row=2, column=0, sticky="ew",
                          padx=T.PAD_MD, pady=T.PAD_SM)
        ctk.CTkLabel(
            warning_card,
            text="⚠  HIGH-RISK ACTION  ⚠",
            font=T.FONT_BODY_BOLD, text_color=T.STATUS_ERROR,
        ).pack(anchor="w", padx=T.PAD_MD, pady=(T.PAD_SM, 0))
        ctk.CTkLabel(
            warning_card,
            text=(
                "Mass DM is the fastest way to get an account flagged or "
                "banned. Daily cap is hard-coded to "
                f"{db.DAILY_CAPS['dm']} DMs/day. Inter-DM gap is 5-15 min. "
                "Use 6+ distinct templates so the same string never repeats "
                "within a session. Only sends to accounts you already follow."
            ),
            font=T.FONT_SMALL, text_color=T.FG_PRIMARY,
            wraplength=900, justify="left",
        ).pack(anchor="w", padx=T.PAD_MD, pady=(0, T.PAD_SM))

        # ── Body: template editor (left) + run controls (right) ────────
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=3, column=0, sticky="nsew",
                  padx=T.PAD_MD, pady=(0, T.PAD_MD))
        body.grid_columnconfigure(0, weight=2)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        # ── Templates editor ──
        templates_card = Card(body, title="DM message templates")
        templates_card.grid(row=0, column=0, sticky="nsew", padx=(0, T.PAD_SM))

        ctk.CTkLabel(
            templates_card.body,
            text="One message per line. Bot picks at random per send.",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(anchor="w")
        self._templates_box = ctk.CTkTextbox(
            templates_card.body, font=T.FONT_BODY, wrap="word",
            border_width=1, border_color=T.BORDER,
            fg_color=T.BG_INPUT, text_color=T.FG_PRIMARY,
        )
        self._templates_box.pack(fill="both", expand=True, pady=T.PAD_SM)

        save_row = ctk.CTkFrame(templates_card.body, fg_color="transparent")
        save_row.pack(fill="x", pady=(0, T.PAD_XS))
        IconButton(
            save_row, text="Save templates", width=140, variant="success",
            command=self._save_templates,
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            save_row, text="Reload from file", width=140,
            command=self._load_templates_from_file,
        ).pack(side="left", padx=T.PAD_XS)
        self._template_status = ctk.CTkLabel(
            save_row, text="", font=T.FONT_LABEL,
            text_color=T.STATUS_ACTIVE,
        )
        self._template_status.pack(side="left", padx=T.PAD_MD)

        # ── Run controls ──
        controls_card = Card(body, title="Run")
        controls_card.grid(row=0, column=1, sticky="nsew", padx=(T.PAD_SM, 0))

        ctk.CTkLabel(
            controls_card.body,
            text="How many DMs this run (max):",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(anchor="w")
        self._per_run_entry = ctk.CTkEntry(
            controls_card.body, width=80,
            fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
        )
        self._per_run_entry.insert(0, str(DM_PER_RUN_DEFAULT))
        self._per_run_entry.pack(anchor="w", pady=T.PAD_XS)

        ctk.CTkLabel(
            controls_card.body,
            text=(
                f"Hard cap: {db.DAILY_CAPS['dm']}/day per account, "
                "enforced at the DB layer."
            ),
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
            wraplength=300, justify="left",
        ).pack(anchor="w", pady=(T.PAD_SM, T.PAD_MD))

        self._run_btn = IconButton(
            controls_card.body, text="▶ Run Mass DM",
            width=200, variant="accent",
            command=self._run_mass_dm,
        )
        self._run_btn.pack(pady=T.PAD_SM)

        # Stop button — disabled until a mass-DM one-shot is running for
        # the selected account. Crucial here because inter-DM gaps are
        # 5-15 min — without cooperative stop the user would wait that
        # long for the worker to exit.
        self._stop_btn = IconButton(
            controls_card.body, text="⏹ Stop Mass DM",
            width=200, variant="destructive",
            command=self._stop_mass_dm,
        )
        self._stop_btn.pack(pady=T.PAD_XS)
        self._stop_btn.configure(state="disabled")

        IconButton(
            controls_card.body, text="↻ Refresh stats", width=200,
            command=self._refresh_stats,
        ).pack(pady=T.PAD_XS)

    # ──────────────────────────────────────────────────────────────────
    # Account selector + stats
    # ──────────────────────────────────────────────────────────────────

    def _refresh_account_list(self):
        try:
            db.init_db()
            accts = db.get_all_accounts()
        except Exception:
            accts = []
        names = [a["username"] for a in accts] or ["(none)"]
        self._account_menu.configure(values=names)
        if self._account_menu.get() not in names:
            self._account_menu.set(names[0])
            self._switch_account(names[0])

    def _switch_account(self, username: str):
        self._selected_username = None if username == "(none)" else username
        self._refresh_stats()

    def _refresh_stats(self):
        if not self._selected_username:
            for tile in (self._stat_pool, self._stat_pending,
                         self._stat_sent_total):
                tile.set_value(0)
            self._stat_sent_today.set_value(f"0 / {db.DAILY_CAPS['dm']}")
            return
        try:
            db.init_db()
            counts = db.count_dm_status(self._selected_username)
            sent_today = db.get_daily_counts(self._selected_username).get("dm", 0)
        except Exception:
            counts = {"pending": 0, "sent": 0, "skipped": 0, "failed": 0}
            sent_today = 0

        pool_total = sum(counts.values())
        self._stat_pool.set_value(pool_total)
        self._stat_pending.set_value(counts["pending"])

        cap = db.DAILY_CAPS["dm"]
        color = T.STATUS_ACTIVE if sent_today < cap * 0.8 else (
            T.STATUS_COOLDOWN if sent_today < cap else T.STATUS_ERROR
        )
        self._stat_sent_today.set_value(f"{sent_today} / {cap}", color=color)
        self._stat_sent_total.set_value(counts["sent"])

    def _start_refresh(self):
        try:
            app = self.winfo_toplevel()
            is_visible = (
                getattr(app, "is_current_tab", None)
                and app.is_current_tab("dm_campaign")
            )
        except Exception:
            is_visible = True
        if is_visible:
            try:
                self._refresh_stats()
                self._refresh_stop_button()
            except Exception:
                pass
        self.after(self.REFRESH_MS, self._start_refresh)

    def on_tab_shown(self):
        try:
            self._refresh_stats()
            self._refresh_stop_button()
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────
    # Template editor
    # ──────────────────────────────────────────────────────────────────

    def _load_templates_from_file(self):
        text = ""
        if os.path.exists(DM_TEMPLATES_FILE):
            with open(DM_TEMPLATES_FILE, "r", encoding="utf-8") as f:
                text = f.read()
        self._templates_box.delete("1.0", "end")
        self._templates_box.insert("1.0", text)
        self._template_status.configure(text="Loaded", text_color=T.FG_SECONDARY)
        self.after(2000, lambda: self._template_status.configure(text=""))

    def _save_templates(self):
        text = self._templates_box.get("1.0", "end").strip()
        os.makedirs(os.path.dirname(DM_TEMPLATES_FILE), exist_ok=True)
        with open(DM_TEMPLATES_FILE, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        # Count non-comment, non-blank lines so user knows the bank size
        n = sum(
            1 for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        self._template_status.configure(
            text=f"✓ Saved ({n} template{'s' if n != 1 else ''})",
            text_color=T.STATUS_ACTIVE,
        )
        if n < 4:
            messagebox.showwarning(
                "Few templates",
                f"You saved only {n} template(s). Mass DM with so few "
                f"templates is a strong spam signal — IG will see the same "
                f"string sent multiple times. Recommend 6+.",
            )
        self.after(3000, lambda: self._template_status.configure(text=""))

    # ──────────────────────────────────────────────────────────────────
    # Run Mass DM
    # ──────────────────────────────────────────────────────────────────

    def _run_mass_dm(self):
        if not self._selected_username:
            messagebox.showwarning("No account", "Select an account first")
            return

        # Save templates before running so the worker process picks them up
        self._save_templates()

        try:
            per_run = int(self._per_run_entry.get())
        except (TypeError, ValueError):
            per_run = DM_PER_RUN_DEFAULT
        per_run = max(1, min(per_run, db.DAILY_CAPS["dm"]))

        db.init_db()
        acct = db.get_account(self._selected_username)
        if not acct:
            return

        candidates = db.get_dm_candidates(self._selected_username, limit=per_run * 2)
        if not candidates:
            messagebox.showinfo(
                "No candidates",
                "No followed users are awaiting a DM. Run Mass Follow from "
                "the Targets tab first to build a follow pool.",
            )
            return

        sent_today = db.get_daily_counts(self._selected_username).get("dm", 0)
        remaining = db.DAILY_CAPS["dm"] - sent_today
        if remaining <= 0:
            messagebox.showwarning(
                "Daily cap reached",
                f"@{self._selected_username} has already sent "
                f"{sent_today}/{db.DAILY_CAPS['dm']} DMs today. "
                f"Wait until tomorrow.",
            )
            return

        will_attempt = min(per_run, remaining)
        if not messagebox.askyesno(
            "Confirm mass DM",
            f"Send up to {will_attempt} DMs from @{self._selected_username}?\n\n"
            f"Pool: {len(candidates)} eligible | "
            f"Today: {sent_today}/{db.DAILY_CAPS['dm']} | "
            f"Per-DM gap: 5-15 min\n\n"
            f"Total run time: ~{will_attempt * 10}-{will_attempt * 15} minutes.\n\n"
            f"This is the highest-ban-risk action the bot performs. "
            f"Proceed?",
        ):
            return

        # Refuse if one's already running for this account
        app = self.winfo_toplevel()
        existing = app.get_running_one_shots(
            kind="mass_dm", account=self._selected_username,
        )
        if existing:
            messagebox.showinfo(
                "Already running",
                f"Mass DM is already running for @{self._selected_username}. "
                f"Click ⏹ Stop Mass DM first.",
            )
            return

        stop_event = multiprocessing.Event()
        p = multiprocessing.Process(
            target=_mass_dm_process,
            args=(acct["username"], acct["adspower_id"],
                  will_attempt, stop_event),
            name=f"mass_dm-{acct['username']}",
            daemon=True,
        )
        p.start()
        app.register_one_shot(p, stop_event, "mass_dm", acct["username"])
        self._refresh_stop_button()

        messagebox.showinfo(
            "Started",
            f"Mass DM worker spawned for @{self._selected_username} "
            f"(up to {will_attempt} sends). Watch the Logs tab. "
            f"Click ⏹ Stop Mass DM to halt early — the worker will exit "
            f"within seconds even if it's mid-gap.",
        )

    def _stop_mass_dm(self):
        """Cooperative stop. Signals stop_event on the running mass-DM
        worker; the inter-DM gap (5-15min) is via Event.wait so the stop
        interrupts immediately, not at the end of the gap."""
        if not self._selected_username:
            return
        app = self.winfo_toplevel()
        n = app.stop_one_shots(
            kind="mass_dm", account=self._selected_username,
        )
        if n:
            messagebox.showinfo(
                "Stop requested",
                f"Stop signaled for @{self._selected_username}'s mass-DM "
                f"worker. It will exit on the next iteration boundary "
                f"or interrupt its inter-DM gap immediately. The browser "
                f"will close cleanly via AdsPower.",
            )
        self._refresh_stop_button()

    def _refresh_stop_button(self):
        """Enable/disable the Stop Mass DM button based on whether a
        worker is currently running for the selected account."""
        if not hasattr(self, "_stop_btn"):
            return
        if not self._selected_username:
            self._stop_btn.configure(state="disabled")
            return
        try:
            app = self.winfo_toplevel()
            running = app.get_running_one_shots(
                kind="mass_dm", account=self._selected_username,
            )
            self._stop_btn.configure(
                state="normal" if running else "disabled"
            )
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Top-level worker entry point — must be picklable for multiprocessing
# ─────────────────────────────────────────────────────────────────────────────

def _mass_dm_process(username: str, adspower_id: str, max_count: int,
                      stop_event=None):
    """One-shot worker: open browser, run mass DM, exit. Same shape as
    the other manual-trigger workers (mass_follow_process / follower
    scrape).

    Cooperative stop_event is critical here — the inter-DM gap is 5-15
    minutes, which means a non-cooperative stop could leave the user
    waiting that long after clicking Stop. run_mass_dm uses
    Event.wait(gap) instead of time.sleep so the gap is interruptible
    in milliseconds."""
    from worker import _make_logger
    log = _make_logger(username)
    log.info(f"Mass DM worker started — max_count={max_count}")

    from core.bot import InstagramBot, CheckpointDetected
    from tasks.dm import run_mass_dm
    from config import DRY_RUN

    bot = InstagramBot(username, adspower_id, log, dry_run=DRY_RUN)
    try:
        bot.open_browser()
        if not bot.is_logged_in():
            log.error("Not logged in — aborting mass DM")
            return
        sent = run_mass_dm(bot, max_count=max_count, stop_event=stop_event)
        log.info(f"Mass DM complete — {sent} sent")
    except CheckpointDetected as c:
        log.error(f"Checkpoint during mass DM: {c}")
    except Exception as e:
        log.exception(f"Mass DM error: {e}")
    finally:
        try:
            bot.close_browser()
        except Exception:
            pass
        log.info("Mass DM worker exited")
