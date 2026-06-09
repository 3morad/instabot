"""
Target Posts tab — per-account commenter scraping + mass-follow.

Three columns:
  Left   — pick account, paste post URLs, save them
  Middle — list of configured target posts for that account (with last_scraped_at)
  Right  — list of scraped commenters, status counters, Export CSV, Run Mass Follow

Run Mass Follow is a manual button that spawns a one-off worker process to
follow up to N pending scraped users for the selected account. Daily caps
still apply — if the account has 0 follows remaining today, the run exits
quickly with that note in the log.
"""
from __future__ import annotations

import csv
import multiprocessing
import os

import customtkinter as ctk
from tkinter import filedialog, messagebox

import data.db as db
from ui import theme as T
from ui.widgets import Card, IconButton, PageHeader, StatTile


# Maximum scraped users a single Run Mass Follow click attempts. The cap
# itself (50/day) is enforced inside engagement.run_mass_follow regardless.
MASS_FOLLOW_PER_RUN = 25


class TargetPostsTab(ctk.CTkFrame):
    REFRESH_MS = 3000

    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        self._selected_username: str | None = None
        # 'posts' (default) shows the target_posts list and adds to that
        # table; 'profiles' switches the middle column to target_profiles
        # (follower-list sources). The right column (scraped users) is
        # shared because both sources write to the same scraped_users table.
        self._target_mode: str = "posts"
        # Cache the signature of the scraped-users list we last rendered
        # so we can skip the destroy/rebuild dance when nothing changed.
        # Without this we were churning ~200 widgets every 3s even when
        # the tab was hidden, which was the single worst freeze offender.
        self._scraped_sig: tuple = ()
        self._build()
        # Defer the initial DB load + polling loop start. All tabs share
        # the UI thread; loading each tab synchronously in __init__ was
        # making startup feel frozen with many accounts.
        self.after(60, self._refresh_account_list)
        self.after(160, self._start_refresh)

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        header = PageHeader(
            self, "Targets",
            "Scrape post commenters or profile followers, then mass-follow",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        # Account selector bar
        bar = Card(self, title="")
        bar.grid(row=1, column=0, sticky="ew",
                 padx=T.PAD_MD, pady=T.PAD_SM)
        ctk.CTkLabel(
            bar.body, text="Account:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))

        self._account_menu = ctk.CTkOptionMenu(
            bar.body, values=["(none)"], width=240,
            command=self._switch_account,
            fg_color=T.BG_INPUT,
            button_color=T.BG_CARD_2,
            button_hover_color=T.BORDER_FOCUS,
            text_color=T.FG_PRIMARY,
        )
        self._account_menu.pack(side="left")

        IconButton(
            bar.body, text="↻", width=32,
            command=self._refresh_account_list,
        ).pack(side="left", padx=T.PAD_SM)

        # ── Posts | Profiles toggle ────────────────────────────────────
        # Single segmented control that switches the body between two
        # parallel surfaces. Same scraped_users sink for both.
        ctk.CTkLabel(
            bar.body, text="Source:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(T.PAD_MD, T.PAD_SM))
        self._mode_seg = ctk.CTkSegmentedButton(
            bar.body,
            values=["Posts", "Profiles"],
            fg_color=T.BG_INPUT,
            selected_color=T.ACCENT,
            selected_hover_color=T.ACCENT_HOVER,
            unselected_color=T.BG_CARD_2,
            unselected_hover_color=T.BORDER_FOCUS,
            text_color=T.FG_PRIMARY,
            command=self._on_mode_change,
        )
        self._mode_seg.set("Posts")
        self._mode_seg.pack(side="left")

        # Stat tiles on the right of the bar
        stats = ctk.CTkFrame(bar.body, fg_color="transparent")
        stats.pack(side="right")
        self._stat_total    = StatTile(stats, "Scraped",  "0",  width=110, height=70)
        self._stat_pending  = StatTile(stats, "Pending",  "0",  width=110, height=70,
                                       value_color=T.STATUS_COOLDOWN)
        self._stat_followed = StatTile(stats, "Followed", "0",  width=110, height=70,
                                       value_color=T.STATUS_ACTIVE)
        for w in (self._stat_total, self._stat_pending, self._stat_followed):
            w.pack(side="left", padx=T.PAD_XS)

        # Three-column body
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=2, column=0, sticky="nsew",
                  padx=T.PAD_MD, pady=(0, T.PAD_MD))
        for c, w in enumerate([1, 1, 2]):
            body.grid_columnconfigure(c, weight=w)
        body.grid_rowconfigure(0, weight=1)

        # ── Column 1: paste URLs ──
        add_card = Card(body, title="Add targets")
        add_card.grid(row=0, column=0, sticky="nsew", padx=(0, T.PAD_SM))

        self._add_hint = ctk.CTkLabel(
            add_card.body,
            text="Paste post URLs, one per line:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        )
        self._add_hint.pack(anchor="w")
        self._url_box = ctk.CTkTextbox(
            add_card.body, font=T.FONT_BODY,
            border_width=1, border_color=T.BORDER,
            fg_color=T.BG_INPUT, text_color=T.FG_PRIMARY,
            height=200,
        )
        self._url_box.pack(fill="both", expand=True, pady=T.PAD_SM)

        IconButton(
            add_card.body, text="+ Add to list", variant="accent", width=160,
            command=self._add_urls,
        ).pack(pady=(T.PAD_SM, 0))

        self._add_status = ctk.CTkLabel(
            add_card.body, text="", font=T.FONT_LABEL,
            text_color=T.STATUS_ACTIVE,
        )
        self._add_status.pack(pady=T.PAD_XS)

        # ── Column 2: configured target posts ──
        list_card = Card(body, title="Configured targets")
        list_card.grid(row=0, column=1, sticky="nsew", padx=T.PAD_SM)

        list_actions = ctk.CTkFrame(list_card.body, fg_color="transparent")
        list_actions.pack(fill="x", pady=(0, T.PAD_SM))
        self._scrape_next_profile_btn = IconButton(
            list_actions, text="Run profile scrape", width=150,
            variant="info", command=self._scrape_next_profile_now,
        )
        self._scrape_next_profile_btn.pack(side="left")
        self._scrape_next_profile_btn.configure(state="disabled")

        self._targets_scroll = ctk.CTkScrollableFrame(
            list_card.body, fg_color="transparent",
        )
        self._targets_scroll.pack(fill="both", expand=True)

        # ── Column 3: scraped users + mass follow ──
        # Title is source-agnostic since both posts (commenters) and
        # profiles (followers) feed the same scraped_users table.
        right_card = Card(body, title="Scraped users (commenters + followers)")
        right_card.grid(row=0, column=2, sticky="nsew", padx=(T.PAD_SM, 0))

        actions = ctk.CTkFrame(right_card.body, fg_color="transparent")
        actions.pack(fill="x", pady=(0, T.PAD_SM))
        self._mass_follow_btn = IconButton(
            actions, text=f"▶ Run Mass Follow ({MASS_FOLLOW_PER_RUN})",
            width=200, variant="accent",
            command=self._run_mass_follow,
        )
        self._mass_follow_btn.pack(side="left", padx=(0, T.PAD_SM))
        # Stop button — disabled until a mass-follow one-shot is running
        # for the currently-selected account. Polls every 2s via
        # _refresh_stop_buttons.
        self._stop_mass_follow_btn = IconButton(
            actions, text="⏹ Stop", width=80,
            variant="destructive",
            command=self._stop_mass_follow,
        )
        self._stop_mass_follow_btn.pack(side="left", padx=(0, T.PAD_SM))
        self._stop_mass_follow_btn.configure(state="disabled")

        self._stop_follower_scrape_btn = IconButton(
            actions, text="Stop Scrape", width=105,
            variant="destructive",
            command=self._stop_follower_scrape,
        )
        self._stop_follower_scrape_btn.pack(side="left", padx=(0, T.PAD_SM))
        self._stop_follower_scrape_btn.configure(state="disabled")

        IconButton(
            actions, text="Export CSV", width=110,
            command=self._export_csv,
        ).pack(side="left")

        # Re-filter pool: re-runs the (now stricter) American-male filter
        # against existing pending scraped_users. Marks failures as
        # 'skipped' so mass-follow doesn't follow them. The check below
        # the button shows the new filter rules in use.
        self._refilter_btn = IconButton(
            actions, text="🔍 Re-filter pool", width=140,
            command=self._refilter_pool,
        )
        self._refilter_btn.pack(side="left", padx=T.PAD_XS)

        IconButton(
            actions, text="↻", width=32,
            command=self._manual_refresh_scraped,
        ).pack(side="right")

        self._scraped_scroll = ctk.CTkScrollableFrame(
            right_card.body, fg_color="transparent",
        )
        self._scraped_scroll.pack(fill="both", expand=True)

    # ──────────────────────────────────────────────────────────────────
    # Account selection
    # ──────────────────────────────────────────────────────────────────

    def _refresh_account_list(self):
        try:
            db.init_db()
            accts = db.get_all_accounts()
        except Exception:
            accts = []
        names = [a["username"] for a in accts] or ["(none)"]
        self._account_menu.configure(values=names)
        # Preserve selection if still present, otherwise pick first
        current = self._account_menu.get()
        if current not in names:
            self._account_menu.set(names[0])
            self._switch_account(names[0])

    def _switch_account(self, username: str):
        self._selected_username = None if username == "(none)" else username
        # Materialize the shared scraped pool into this account so the
        # list below reflects everything ALL accounts scraped (not just
        # this one's harvest). Done once per account-switch — it's a cheap
        # idempotent INSERT...SELECT and keeps the periodic refresh tick
        # free of writes. Gated by config.SHARE_SCRAPED_POOL.
        if self._selected_username:
            try:
                import config as _c
                if getattr(_c, "SHARE_SCRAPED_POOL", False):
                    db.init_db()
                    added = db.sync_shared_scraped_pool(self._selected_username)
                    if added:
                        self._scraped_sig = ()  # force list rebuild
            except Exception:
                pass
        self._refresh_targets()
        self._refresh_scraped()

    def _on_mode_change(self, value: str):
        """Switch between Posts and Profiles modes. Refreshes the middle
        column to show data from the corresponding target table."""
        self._target_mode = "profiles" if value == "Profiles" else "posts"
        # Update the paste hint so it reflects what kind of URL we expect
        if hasattr(self, "_add_hint"):
            if self._target_mode == "profiles":
                self._add_hint.configure(
                    text="Paste profile URLs or @handles, one per line:"
                )
            else:
                self._add_hint.configure(
                    text="Paste post URLs, one per line:"
                )
        if hasattr(self, "_scrape_next_profile_btn"):
            self._scrape_next_profile_btn.configure(
                state="normal" if self._target_mode == "profiles" else "disabled"
            )
        self._refresh_targets()

    # ──────────────────────────────────────────────────────────────────
    # Target post / profile management (mode-routed)
    # ──────────────────────────────────────────────────────────────────

    def _add_urls(self):
        """Add URLs to either target_posts or target_profiles based on
        the current mode toggle. Validation rules differ:
          - Posts:    require '/p/SHORTCODE/' shape
          - Profiles: any path is accepted; @handles get auto-prefixed
            with https://www.instagram.com/ by add_target_profiles
        """
        if not self._selected_username:
            messagebox.showwarning("No account", "Select an account first")
            return
        text = self._url_box.get("1.0", "end").strip()
        if not text:
            return
        urls = [u.strip() for u in text.splitlines() if u.strip()]

        db.init_db()
        if self._target_mode == "profiles":
            # Looser validation — IG handles are 2-30 chars [A-Za-z0-9._]
            n = db.add_target_profiles(self._selected_username, urls)
            self._add_status.configure(
                text=f"✓ Added {n} new profile target(s)"
            )
        else:
            # Posts must be /p/SHORTCODE/
            urls = [u for u in urls
                    if "instagram.com/" in u
                    or u.startswith("/p/")
                    or u.startswith("p/")]
            if not urls:
                messagebox.showwarning(
                    "No valid URLs",
                    "Paste full Instagram post URLs "
                    "(https://www.instagram.com/p/SHORTCODE/)",
                )
                return
            n = db.add_target_posts(self._selected_username, urls)
            self._add_status.configure(
                text=f"✓ Added {n} new post target(s)"
            )

        self.after(3000, lambda: self._add_status.configure(text=""))
        self._url_box.delete("1.0", "end")
        self._refresh_targets()

    def _refresh_targets(self):
        for w in self._targets_scroll.winfo_children():
            w.destroy()

        if not self._selected_username:
            ctk.CTkLabel(
                self._targets_scroll, text="(select an account)",
                text_color=T.FG_MUTED, font=T.FONT_LABEL,
            ).pack(pady=T.PAD_MD)
            return

        try:
            db.init_db()
            if self._target_mode == "profiles":
                targets = db.get_target_profiles(self._selected_username)
                url_key = "profile_url"
                empty_msg = "No target profiles yet — paste profile URLs or @handles on the left"
            else:
                targets = db.get_target_posts(self._selected_username)
                url_key = "post_url"
                empty_msg = "No target posts yet — paste post URLs on the left"
        except Exception:
            targets = []
            url_key = "post_url"
            empty_msg = "No targets"

        if not targets:
            ctk.CTkLabel(
                self._targets_scroll, text=empty_msg,
                text_color=T.FG_MUTED, font=T.FONT_LABEL,
            ).pack(pady=T.PAD_MD)
            return

        for t in targets:
            row = ctk.CTkFrame(
                self._targets_scroll, fg_color=T.BG_CARD_2,
                corner_radius=T.RADIUS_SM,
            )
            row.pack(fill="x", pady=1)

            url = t[url_key]
            text_frame = ctk.CTkFrame(row, fg_color="transparent")
            text_frame.pack(side="left", fill="x", expand=True,
                            padx=T.PAD_SM, pady=T.PAD_XS)
            ctk.CTkLabel(
                text_frame,
                text=url[:60] + ("…" if len(url) > 60 else ""),
                font=T.FONT_BODY, text_color=T.FG_PRIMARY, anchor="w",
            ).pack(anchor="w")
            last = t.get("last_scraped_at") or "never"
            ctk.CTkLabel(
                text_frame,
                text=f"scraped {t.get('scrape_count', 0)}× • last: {last[:19]}",
                font=T.FONT_SMALL, text_color=T.FG_MUTED, anchor="w",
            ).pack(anchor="w")

            # Per-row "Scrape Now" only makes sense for profiles since
            # post scrapes piggyback the active loop. For profiles we
            # offer an on-demand button that fires a one-shot worker.
            if self._target_mode == "profiles":
                IconButton(
                    row, text="▶ Scrape", width=80, variant="info",
                    command=lambda u=url, tid=t["id"]: self._scrape_profile_now(u, tid),
                ).pack(side="right", padx=T.PAD_XS, pady=T.PAD_XS)

            IconButton(
                row, text="✕", width=32, variant="destructive",
                command=lambda tid=t["id"]: self._delete_target(tid),
            ).pack(side="right", padx=T.PAD_XS, pady=T.PAD_XS)

    def _delete_target(self, target_id: int):
        db.init_db()
        if self._target_mode == "profiles":
            db.delete_target_profile(target_id)
        else:
            db.delete_target_post(target_id)
        self._refresh_targets()

    def _scrape_next_profile_now(self):
        """Scrape ALL configured target profiles for the selected account,
        one after another, in a single worker/browser session."""
        if not self._selected_username:
            messagebox.showwarning("No account", "Select an account first")
            return
        if self._target_mode != "profiles":
            messagebox.showinfo(
                "Switch to Profiles",
                "Use the Source control at the top and select Profiles first.",
            )
            return
        db.init_db()
        targets = db.get_target_profiles(self._selected_username)
        if not targets:
            messagebox.showinfo(
                "No profiles",
                "Add at least one profile target first.",
            )
            return

        # Refuse if a follower-scrape is already running for this account.
        app = self.winfo_toplevel()
        if app.get_running_one_shots(
            kind="follower_scrape", account=self._selected_username,
        ):
            messagebox.showinfo(
                "Already running",
                f"A follower scrape is already running for "
                f"@{self._selected_username}. Use Stop Scrape first.",
            )
            return

        if not messagebox.askyesno(
            "Run profile scrape",
            f"Spawn a worker for @{self._selected_username} to scrape "
            f"ALL {len(targets)} target profile(s) in sequence?\n\n"
            f"Each profile: followers list + commenters from its recent "
            f"posts, with a human-paced gap between profiles. Use "
            f"⏹ Stop Scrape to abort early.",
        ):
            return

        acct = db.get_account(self._selected_username)
        if not acct:
            return

        stop_event = multiprocessing.Event()
        p = multiprocessing.Process(
            target=_follower_scrape_process,
            # profile_url=None → ALL profiles mode
            args=(acct["username"], acct["adspower_id"], None, stop_event, None),
            name=f"follower_scrape-{acct['username']}",
            daemon=True,
        )
        p.start()
        app.register_one_shot(p, stop_event, "follower_scrape", acct["username"])
        self._refresh_stop_buttons()
        messagebox.showinfo(
            "Started",
            f"Scraping {len(targets)} profile(s) for "
            f"@{self._selected_username} in sequence. Watch the Logs tab.",
        )

    def _scrape_profile_now(self, profile_url: str, target_id: int | None = None):
        """Spawn a one-shot worker process that opens the bot account's
        browser, navigates to `profile_url`, scrapes followers, persists
        to scraped_users."""
        if not self._selected_username:
            return
        if not messagebox.askyesno(
            "Scrape followers",
            f"Spawn a worker for @{self._selected_username} to scrape "
            f"followers from:\n\n{profile_url}\n\n"
            f"This opens the account's browser and visits the profile. "
            f"Use ⏹ Stop next to Mass Follow to abort early.",
        ):
            return

        db.init_db()
        acct = db.get_account(self._selected_username)
        if not acct:
            return

        stop_event = multiprocessing.Event()
        p = multiprocessing.Process(
            target=_follower_scrape_process,
            args=(acct["username"], acct["adspower_id"],
                  profile_url, stop_event, target_id),
            name=f"follower_scrape-{acct['username']}",
            daemon=True,
        )
        p.start()
        app = self.winfo_toplevel()
        app.register_one_shot(p, stop_event, "follower_scrape", acct["username"])

        messagebox.showinfo(
            "Started",
            f"Follower-scrape worker spawned for @{self._selected_username}. "
            f"Watch the Logs tab for progress.",
        )

    # ──────────────────────────────────────────────────────────────────
    # Scraped users
    # ──────────────────────────────────────────────────────────────────

    def _manual_refresh_scraped(self):
        """↻ button: pull in any newly-shared scraped users (from other
        accounts' scrapes), then rebuild the list. Kept separate from the
        periodic _refresh_scraped so the 3s tick stays write-free."""
        if self._selected_username:
            try:
                import config as _c
                if getattr(_c, "SHARE_SCRAPED_POOL", False):
                    db.init_db()
                    if db.sync_shared_scraped_pool(self._selected_username):
                        self._scraped_sig = ()  # force rebuild
            except Exception:
                pass
        self._refresh_scraped()

    def _refresh_scraped(self):
        if not self._selected_username:
            # Reset cache so re-selecting an account always rebuilds.
            if self._scraped_sig:
                for w in self._scraped_scroll.winfo_children():
                    w.destroy()
                self._scraped_sig = ()
            return

        db.init_db()
        try:
            counts = db.count_scraped_users(self._selected_username)
            users = db.get_scraped_users(self._selected_username, limit=200)
        except Exception:
            counts = {"pending": 0, "followed": 0, "skipped": 0, "failed": 0}
            users = []

        # Update stat tiles (cheap, no widget churn)
        self._stat_total.set_value(sum(counts.values()))
        self._stat_pending.set_value(counts["pending"])
        self._stat_followed.set_value(counts["followed"])

        # Build a signature for the visible list so we can skip the
        # destroy/rebuild when nothing changed since the last tick.
        # Signature includes the selected account so switching accounts
        # always rebuilds. Tuple of (id, status) per row is enough to
        # catch the cases the user can see (status flips, new rows).
        sig = (self._selected_username,) + tuple(
            (u.get("id"), u.get("mass_follow_status", "pending"))
            for u in users
        )
        if sig == self._scraped_sig:
            return
        self._scraped_sig = sig

        for w in self._scraped_scroll.winfo_children():
            w.destroy()

        if not users:
            ctk.CTkLabel(
                self._scraped_scroll,
                text="No scraped users yet — workers will fill this on their cycle",
                text_color=T.FG_MUTED, font=T.FONT_LABEL,
            ).pack(pady=T.PAD_MD)
            return

        # Header row
        header = ctk.CTkFrame(self._scraped_scroll, fg_color=T.BG_DARK)
        header.pack(fill="x")
        for col, w in [("Username", 160), ("Display name", 180), ("Status", 100)]:
            ctk.CTkLabel(
                header, text=col, font=T.FONT_BODY_BOLD,
                text_color=T.FG_SECONDARY, width=w, anchor="w",
            ).pack(side="left", padx=T.PAD_XS)

        for i, u in enumerate(users, 1):
            bg = T.BG_CARD if i % 2 == 0 else T.BG_CARD_2
            row = ctk.CTkFrame(self._scraped_scroll, fg_color=bg)
            row.pack(fill="x", pady=1)
            ctk.CTkLabel(
                row, text=f"@{u['scraped_username']}", width=160, anchor="w",
                font=T.FONT_BODY, text_color=T.FG_PRIMARY,
            ).pack(side="left", padx=T.PAD_XS)
            ctk.CTkLabel(
                row, text=u.get("scraped_display_name") or "—", width=180, anchor="w",
                font=T.FONT_SMALL, text_color=T.FG_SECONDARY,
            ).pack(side="left", padx=T.PAD_XS)

            status = u.get("mass_follow_status", "pending")
            color = {
                "pending":  T.STATUS_COOLDOWN,
                "followed": T.STATUS_ACTIVE,
                "skipped":  T.FG_MUTED,
                "failed":   T.STATUS_ERROR,
            }.get(status, T.FG_MUTED)
            ctk.CTkLabel(
                row, text=status, width=100, anchor="w",
                font=T.FONT_SMALL, text_color=color,
            ).pack(side="left", padx=T.PAD_XS)

    def _export_csv(self):
        if not self._selected_username:
            messagebox.showwarning("No account", "Select an account first")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
            initialfile=f"scraped_{self._selected_username}.csv",
        )
        if not path:
            return
        db.init_db()
        rows = db.get_scraped_users(self._selected_username)
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow([
                "scraped_username", "scraped_display_name",
                "target_post_url", "scraped_at", "mass_follow_status",
            ])
            for r in rows:
                w.writerow([
                    r["scraped_username"],
                    r.get("scraped_display_name", ""),
                    r.get("target_post_url", ""),
                    r.get("scraped_at", ""),
                    r.get("mass_follow_status", ""),
                ])
        messagebox.showinfo("Exported", f"Wrote {len(rows)} rows to {path}")

    # ──────────────────────────────────────────────────────────────────
    # Re-filter pending pool (clean up handles from older / looser filter runs)
    # ──────────────────────────────────────────────────────────────────

    def _sync_grok_key_from_settings(self) -> str:
        """Return the current Settings-tab Grok key and patch config."""
        try:
            app = self.winfo_toplevel()
            settings_tab = getattr(app, "_tabs", {}).get("settings")
            settings = settings_tab.get_settings() if settings_tab else {}
            api_key = (
                settings.get("grok_key") or settings.get("gemini_key") or ""
            ).strip()
            if api_key:
                import config as _c
                _c.LLM_API_KEY = api_key
                _c.GEMINI_API_KEY = api_key
                return api_key
            import config as _c
            return (
                getattr(_c, "LLM_API_KEY", "")
                or getattr(_c, "GEMINI_API_KEY", "")
                or ""
            )
        except Exception:
            return ""

    def _refilter_pool(self):
        """Re-run the (now stricter) American-male filter against existing
        scraped_users with status='pending'. Failures are marked 'skipped'
        so mass-follow won't follow them. Runs on a background thread so
        the UI doesn't freeze on the Grok call.

        Already-'followed' rows are NOT re-checked — they're done."""
        if not self._selected_username:
            messagebox.showwarning("No account", "Select an account first")
            return

        db.init_db()
        pending = db.get_scraped_users(
            source_username=self._selected_username, status="pending",
        )
        if not pending:
            messagebox.showinfo(
                "Nothing to re-filter",
                f"@{self._selected_username} has no pending scraped users.",
            )
            return

        api_key = self._sync_grok_key_from_settings()
        if not api_key:
            messagebox.showwarning(
                "Grok key missing",
                "Enter your xAI / Grok API Key in Settings, save it, then "
                "run Re-filter pool again.",
            )
            return

        import config as _c
        gender = getattr(_c, "FILTER_GENDER", "male")
        nationality = getattr(_c, "FILTER_NATIONALITY", "american")

        if not messagebox.askyesno(
            "Re-filter pool",
            f"Re-run the identity filter on {len(pending)} pending scraped "
            f"user(s) for @{self._selected_username}.\n\n"
            f"Current filter rules:\n"
            f"  • Gender: {gender}\n"
            f"  • Nationality: {nationality}\n\n"
            f"Failures will be marked 'skipped' so mass-follow won't "
            f"follow them. Already-followed rows are not touched.\n\n"
            f"This calls Grok (~1 request per 50 handles). "
            f"Estimate: {(len(pending) + 49) // 50} request(s).",
        ):
            return

        # Disable button + show "running" hint while the thread works
        self._refilter_btn.configure(state="disabled", text="🔍 Filtering…")

        def _run():
            try:
                from tasks.engagement import refilter_pending_pool
                result = refilter_pending_pool(
                    self._selected_username, api_key=api_key,
                )
                self.after(0, lambda: self._on_refilter_done(result))
            except Exception as e:
                # Capture the error message and re-enable button
                err_msg = str(e)
                self.after(0, lambda: self._on_refilter_error(err_msg))

        import threading
        threading.Thread(target=_run, daemon=True).start()

    def _on_refilter_done(self, result: dict):
        self._refilter_btn.configure(state="normal", text="🔍 Re-filter pool")
        messagebox.showinfo(
            "Re-filter complete",
            f"Checked:       {result['checked']}\n"
            f"Kept pending:  {result['kept_pending']}\n"
            f"Newly skipped: {result['newly_skipped']}\n\n"
            f"Mass-follow will only follow the kept-pending users.",
        )
        self._refresh_scraped()

    def _on_refilter_error(self, msg: str):
        self._refilter_btn.configure(state="normal", text="🔍 Re-filter pool")
        messagebox.showerror("Re-filter failed", msg)

    # ──────────────────────────────────────────────────────────────────
    # Mass follow runner
    # ──────────────────────────────────────────────────────────────────

    def _run_mass_follow(self):
        if not self._selected_username:
            messagebox.showwarning("No account", "Select an account first")
            return

        # Refuse if one's already running for this account — confused UX
        # otherwise (user can't tell which click their Stop targets).
        app = self.winfo_toplevel()
        existing = app.get_running_one_shots(
            kind="mass_follow", account=self._selected_username,
        )
        if existing:
            messagebox.showinfo(
                "Already running",
                f"Mass follow is already running for "
                f"@{self._selected_username}. Use ⏹ Stop first.",
            )
            return

        db.init_db()
        acct = db.get_account(self._selected_username)
        if not acct:
            return

        if not messagebox.askyesno(
            "Run Mass Follow",
            f"Spawn a worker for @{self._selected_username} that follows up to "
            f"{MASS_FOLLOW_PER_RUN} pending scraped users? "
            "Daily follow cap (50) still applies. Press ⏹ Stop to halt mid-run.",
        ):
            return

        # multiprocessing.Event — picklable, works across process boundary.
        # threading.Event would NOT work here (child gets a disconnected copy).
        stop_event = multiprocessing.Event()
        p = multiprocessing.Process(
            target=_mass_follow_process,
            args=(acct["username"], acct["adspower_id"],
                  MASS_FOLLOW_PER_RUN, stop_event),
            name=f"mass_follow-{acct['username']}",
            daemon=True,
        )
        p.start()
        app.register_one_shot(p, stop_event, "mass_follow", acct["username"])
        self._refresh_stop_buttons()

        messagebox.showinfo(
            "Started",
            f"Mass follow worker spawned for @{self._selected_username}. "
            f"Watch the Logs tab. Click ⏹ Stop on this tab to halt early.",
        )

    def _stop_mass_follow(self):
        """Cooperative stop — signals stop_event on the running mass-follow
        worker for the selected account. The worker exits at the next
        candidate boundary OR breaks out of its inter-follow gap, then
        cleans up its browser via AdsPower stop_browser. May take up to
        ~20s to actually exit (current action finishes)."""
        if not self._selected_username:
            return
        app = self.winfo_toplevel()
        n = app.stop_one_shots(
            kind="mass_follow", account=self._selected_username,
        )
        if n:
            messagebox.showinfo(
                "Stop requested",
                f"Stop signaled for @{self._selected_username}'s mass-follow "
                f"worker. It will exit at the next candidate (within ~20s) "
                f"and close its browser cleanly.",
            )
        self._refresh_stop_buttons()

    def _stop_follower_scrape(self):
        if not self._selected_username:
            return
        app = self.winfo_toplevel()
        n = app.stop_one_shots(
            kind="follower_scrape", account=self._selected_username,
        )
        if n:
            messagebox.showinfo(
                "Stop requested",
                f"Stop signaled for @{self._selected_username}'s follower "
                f"scrape worker. It will exit at the next safe checkpoint.",
            )
        self._refresh_stop_buttons()

    def _refresh_stop_buttons(self):
        """Enable/disable per-tab Stop buttons based on whether a one-shot
        is currently running for the selected account. Called from
        _switch_account and on the periodic refresh tick."""
        if not hasattr(self, "_stop_mass_follow_btn"):
            return
        if not self._selected_username:
            self._stop_mass_follow_btn.configure(state="disabled")
            if hasattr(self, "_stop_follower_scrape_btn"):
                self._stop_follower_scrape_btn.configure(state="disabled")
            return
        try:
            app = self.winfo_toplevel()
            running = app.get_running_one_shots(
                kind="mass_follow", account=self._selected_username,
            )
            self._stop_mass_follow_btn.configure(
                state="normal" if running else "disabled"
            )
            scrape_running = app.get_running_one_shots(
                kind="follower_scrape", account=self._selected_username,
            )
            if hasattr(self, "_stop_follower_scrape_btn"):
                self._stop_follower_scrape_btn.configure(
                    state="normal" if scrape_running else "disabled"
                )
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────
    # Live refresh
    # ──────────────────────────────────────────────────────────────────

    def _start_refresh(self):
        # Skip when the tab is hidden — scraped-user re-renders are 200
        # widget destroy/create operations each tick (when the signature
        # changes). The on_tab_shown hook forces a fresh render whenever
        # the user comes back to the tab.
        try:
            app = self.winfo_toplevel()
            is_visible = (
                getattr(app, "is_current_tab", None)
                and app.is_current_tab("target_posts")
            )
        except Exception:
            is_visible = True
        if is_visible:
            try:
                self._refresh_scraped()
                self._refresh_stop_buttons()
            except Exception:
                pass
        self.after(self.REFRESH_MS, self._start_refresh)

    def on_tab_shown(self):
        """Force a fresh render when the user switches back to this tab."""
        try:
            # Reset cache so the next refresh always rebuilds — the data
            # may have moved on while we were hidden.
            self._scraped_sig = ()
            self._refresh_scraped()
            self._refresh_stop_buttons()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Mass follow process entry point — must be top-level so multiprocessing
# can pickle it (a method on the tab class can't be pickled).
# ─────────────────────────────────────────────────────────────────────────────

def _mass_follow_process(username: str, adspower_id: str, max_count: int,
                          stop_event=None):
    """Spawned by the Run Mass Follow button. Opens the AdsPower browser,
    runs engagement.run_mass_follow with the cooperative stop_event,
    then cleans up.

    The `finally` block runs even when the user requested a stop —
    cooperative stop_event lets the loop exit cleanly, so AdsPower's
    stop_browser API is properly called. Process.terminate() would skip
    this and leave Chrome orphaned."""
    from worker import _make_logger
    log = _make_logger(username)
    log.info(f"Mass follow run started — max_count={max_count}")

    from core.bot import InstagramBot, CheckpointDetected
    from tasks.engagement import run_mass_follow
    from config import DRY_RUN

    bot = InstagramBot(username, adspower_id, log, dry_run=DRY_RUN)
    try:
        bot.open_browser()
        if not bot.is_logged_in():
            log.error("Not logged in — aborting mass follow")
            return
        followed = run_mass_follow(
            bot, max_count=max_count, stop_event=stop_event,
        )
        log.info(f"Mass follow complete — {followed} new follows")
    except CheckpointDetected as c:
        log.error(f"Checkpoint during mass follow: {c}")
    except Exception as e:
        log.exception(f"Mass follow error: {e}")
    finally:
        try:
            bot.close_browser()
        except Exception:
            pass
        log.info("Mass follow worker exited")


def _follower_scrape_process(username: str, adspower_id: str,
                              profile_url=None, stop_event=None,
                              target_id: int | None = None):
    """Follower-scrape worker.

    Two modes:
      - SINGLE  (profile_url set): scrape just that one profile. Triggered
        by the per-row ▶ Scrape button.
      - ALL     (profile_url None): walk EVERY configured target profile
        for this account in sequence within one browser session, scraping
        followers + post-commenters from each, marking each scraped, with
        a human-paced gap between profiles. Triggered by "Run profile
        scrape". Stops early if stop_event is set or a checkpoint hits.

    Keeping all profiles in one session is both faster (browser opens once)
    and lower-risk than re-launching AdsPower per target.
    """
    import random
    import time as _time
    from worker import _make_logger
    log = _make_logger(username)

    from core.bot import InstagramBot, CheckpointDetected
    from tasks.follower_scrape import scrape_followers_at
    from config import DRY_RUN

    bot = InstagramBot(username, adspower_id, log, dry_run=DRY_RUN)
    try:
        bot.open_browser()
        if not bot.is_logged_in():
            log.error("Not logged in — aborting follower scrape")
            return

        if profile_url:
            # ── SINGLE profile ────────────────────────────────────────
            log.info(f"Follower-scrape worker started — target: {profile_url}")
            new_count = scrape_followers_at(
                bot, profile_url, stop_event=stop_event,
            )
            if target_id is not None:
                db.mark_profile_scraped(target_id)
            log.info(f"Follower scrape complete — {new_count} new scraped users")
            return

        # ── ALL profiles in sequence ──────────────────────────────────
        targets = db.get_target_profiles(username)
        if not targets:
            log.info("No target profiles configured — nothing to scrape")
            return
        log.info(
            f"Follower-scrape worker started — walking {len(targets)} "
            f"target profile(s) in sequence"
        )
        grand_total = 0
        for i, t in enumerate(targets, 1):
            if stop_event is not None and stop_event.is_set():
                log.info(f"Stop requested — exiting at profile {i-1}/{len(targets)}")
                break
            purl = t["profile_url"]
            log.info(f"── Target {i}/{len(targets)}: {purl}")
            try:
                n = scrape_followers_at(bot, purl, stop_event=stop_event)
                db.mark_profile_scraped(t["id"])
                grand_total += n
                log.info(f"   Target {i}/{len(targets)} done — +{n} new "
                         f"(running total: {grand_total})")
            except CheckpointDetected:
                raise  # action block — bail out of the whole run
            except Exception as e:
                log.warning(f"   Target {i} ({purl}) error: {e}")

            # Human-paced gap before the next profile (skip after the last).
            if i < len(targets):
                gap = random.uniform(30, 75)
                if stop_event is not None:
                    if stop_event.wait(gap):
                        log.info("Stop requested during inter-profile gap")
                        break
                else:
                    _time.sleep(gap)

        log.info(
            f"Follower scrape complete — {grand_total} new scraped users "
            f"across {len(targets)} profile(s)"
        )
    except CheckpointDetected as c:
        log.error(f"Checkpoint during follower scrape: {c}")
    except Exception as e:
        log.exception(f"Follower scrape error: {e}")
    finally:
        try:
            bot.close_browser()
        except Exception:
            pass
        log.info("Follower-scrape worker exited")
