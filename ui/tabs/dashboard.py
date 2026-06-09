"""
Dashboard tab — at-a-glance health view.

Three sections:
  1. State distribution: count of accounts in each state (running/active/error/etc)
  2. Today's action totals (across all accounts) vs the daily caps
  3. Recent action feed (last 50 rows from actions_log, color-coded)

Polls the DB every 3s. Read-only — no actions, no buttons. The point is to
glance at it during a long run and confirm "yes, all 25 of my accounts are
still active and we're well under caps".
"""
from __future__ import annotations

import customtkinter as ctk

import data.db as db
from ui import theme as T
from ui.widgets import Card, PageHeader, StatTile, StatusPill


class DashboardTab(ctk.CTkFrame):
    REFRESH_MS = 3000

    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        # Cache of action-row signatures already rendered. Lets us skip a
        # full destroy/rebuild of the recent-activity feed every 3s — we
        # only rebuild when the set of rows actually changed.
        self._feed_sig: tuple = ()
        # Cache of last state-count + cap-tile values so we can skip
        # widget reconfigures when nothing changed.
        self._last_state_counts: dict = {}
        self._last_cap_totals: dict = {}
        self._build()
        # Defer the first refresh so app launch stays snappy. Without this
        # the tab does a synchronous DB sweep + widget build inside __init__,
        # which blocks every other tab from initialising too.
        self.after(80, self._start_refresh)

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        header = PageHeader(
            self, "Dashboard",
            "Live view of account states, daily cap usage, and recent activity",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        # ── Row 1: state tiles ──
        states_card = Card(self, title="Account states")
        states_card.grid(row=1, column=0, sticky="ew",
                         padx=T.PAD_MD, pady=T.PAD_SM)

        row = ctk.CTkFrame(states_card.body, fg_color="transparent")
        row.pack(fill="x")
        # Tiles by state — order chosen to match how the user thinks about
        # health: green/active first, problem states last.
        self._state_tiles: dict[str, StatTile] = {}
        for state, color in [
            ("active",             T.STATUS_ACTIVE),
            ("running",            T.STATUS_RUNNING),
            ("warmup",             T.STATUS_WARMUP),
            ("setup",              T.STATUS_SETUP),
            ("pending",            T.STATUS_PENDING),
            ("error",              T.STATUS_ERROR),
            ("cooldown",           T.STATUS_COOLDOWN),
            ("needs_verification", T.STATUS_VERIFICATION),
            ("invalid",            T.STATUS_INVALID),
        ]:
            tile = StatTile(row, state, "0", value_color=color, width=130, height=80)
            tile.pack(side="left", padx=T.PAD_XS, pady=T.PAD_XS)
            self._state_tiles[state] = tile

        # ── Row 2: today's totals vs caps ──
        caps_card = Card(self, title="Today (all accounts) vs daily caps")
        caps_card.grid(row=2, column=0, sticky="ew",
                       padx=T.PAD_MD, pady=T.PAD_SM)

        row2 = ctk.CTkFrame(caps_card.body, fg_color="transparent")
        row2.pack(fill="x")
        self._cap_tiles: dict[str, StatTile] = {}
        # Order matters: most-likely-to-trip caps first
        for action in ("follow", "unfollow", "like", "comment", "post"):
            tile = StatTile(row2, action, "0 / 0", width=140, height=80)
            tile.pack(side="left", padx=T.PAD_XS, pady=T.PAD_XS)
            self._cap_tiles[action] = tile

        # ── Row 3: recent activity feed ──
        feed_card = Card(self, title="Recent activity")
        feed_card.grid(row=3, column=0, sticky="nsew",
                       padx=T.PAD_MD, pady=(T.PAD_SM, T.PAD_MD))

        self._feed = ctk.CTkScrollableFrame(feed_card.body, fg_color="transparent")
        self._feed.pack(fill="both", expand=True)

    # ──────────────────────────────────────────────────────────────────
    # Refresh
    # ──────────────────────────────────────────────────────────────────

    def _start_refresh(self):
        # Skip refresh entirely when the dashboard is hidden behind
        # another tab. All tabs share the UI thread, so a tab refreshing
        # 50 widgets every 3s while invisible was a meaningful share of
        # the freeze. The on_tab_shown hook fires a one-off refresh when
        # the user switches back so the data is fresh on display.
        try:
            app = self.winfo_toplevel()
            is_visible = (
                getattr(app, "is_current_tab", None)
                and app.is_current_tab("dashboard")
            )
        except Exception:
            is_visible = True

        if is_visible:
            try:
                self._refresh()
            except Exception:
                pass
        self.after(self.REFRESH_MS, self._start_refresh)

    def on_tab_shown(self):
        """Called by App._show_tab when the user switches to this tab.
        Force an immediate refresh so the data is fresh on display."""
        try:
            self._refresh()
        except Exception:
            pass

    def _refresh(self):
        db.init_db()
        accounts = db.get_all_accounts()

        # State distribution — only reconfigure tiles whose count changed
        # to avoid 9 unconditional widget reconfigures every tick.
        state_counts: dict[str, int] = {k: 0 for k in self._state_tiles}
        for a in accounts:
            s = (a.get("state") or "").lower()
            if s in state_counts:
                state_counts[s] += 1
        for state, tile in self._state_tiles.items():
            new_val = state_counts.get(state, 0)
            if self._last_state_counts.get(state) != new_val:
                tile.set_value(new_val)
        self._last_state_counts = state_counts

        # Daily caps — single aggregate query across all accounts instead
        # of one query per account (was the worst N+1 in the UI). Result
        # buckets are identical; we just compute server-side once.
        agg = db.get_daily_counts_aggregate()
        n_acct = max(1, len(accounts))
        for action, tile in self._cap_tiles.items():
            cap = db.DAILY_CAPS[action] * n_acct
            used = agg.get(action, 0)
            sig = (used, cap)
            if self._last_cap_totals.get(action) == sig:
                continue
            color = T.STATUS_ACTIVE if used < cap * 0.8 else (
                T.STATUS_COOLDOWN if used < cap else T.STATUS_ERROR
            )
            tile.set_value(f"{used} / {cap}", color=color)
            self._last_cap_totals[action] = sig

        # Recent activity feed — diff-update. Only rebuild if the set of
        # rows changed (signature = (id, status) tuple). Without this we
        # were destroying 50 widgets and creating 50 new ones every 3s,
        # even when nothing happened — a major freeze contributor.
        recent = db.get_recent_actions(limit=50)
        sig = tuple((r.get("id"), r.get("status")) for r in recent)
        if sig == self._feed_sig:
            return
        self._feed_sig = sig

        for w in self._feed.winfo_children():
            w.destroy()

        if not recent:
            ctk.CTkLabel(
                self._feed, text="(no activity yet)",
                text_color=T.FG_MUTED, font=T.FONT_LABEL,
            ).pack(pady=T.PAD_MD)
            return

        for r in recent:
            self._render_feed_row(r)

    def _render_feed_row(self, r: dict):
        bg = T.BG_CARD_2
        row = ctk.CTkFrame(self._feed, fg_color=bg, corner_radius=T.RADIUS_SM)
        row.pack(fill="x", pady=1)

        # Time + username
        ts = (r.get("ts") or "")[11:19]  # HH:MM:SS
        ctk.CTkLabel(
            row, text=ts, width=70, anchor="w",
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
        ).pack(side="left", padx=T.PAD_XS)
        ctk.CTkLabel(
            row, text=f"@{r.get('username', '')}", width=140, anchor="w",
            font=T.FONT_BODY, text_color=T.FG_PRIMARY,
        ).pack(side="left")
        ctk.CTkLabel(
            row, text=r.get("action", ""), width=140, anchor="w",
            font=T.FONT_SMALL, text_color=T.FG_SECONDARY,
        ).pack(side="left")

        status = (r.get("status") or "").lower()
        color = {
            "ok":         T.STATUS_ACTIVE,
            "failed":     T.STATUS_ERROR,
            "skipped":    T.FG_MUTED,
            "error":      T.STATUS_ERROR,
            "set":        T.STATUS_COOLDOWN,
            "verification": T.STATUS_VERIFICATION,
        }.get(status, T.FG_SECONDARY)
        ctk.CTkLabel(
            row, text=status, width=100, anchor="w",
            font=T.FONT_BODY_BOLD, text_color=color,
        ).pack(side="left")

        details = (r.get("details") or "")[:80]
        ctk.CTkLabel(
            row, text=details, anchor="w",
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
        ).pack(side="left", padx=T.PAD_XS, fill="x", expand=True)
