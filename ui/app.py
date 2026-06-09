"""
Main application window — sidebar nav layout (NOT CTkTabview).

Layout:
    ┌───────────────────────────────────────────────────────────┐
    │ Header (title, running count, DRY badge, Start, Stop)     │
    ├──────────┬────────────────────────────────────────────────┤
    │          │                                                │
    │ Sidebar  │  Tab content (only one visible at a time)      │
    │  • Dash  │                                                │
    │  • Accts │                                                │
    │  • Lists │                                                │
    │  • Targs │                                                │
    │  • Setts │                                                │
    │  • BioG  │                                                │
    │  • Logs  │                                                │
    │          │                                                │
    ├──────────┴────────────────────────────────────────────────┤
    │ Status bar                                                 │
    └───────────────────────────────────────────────────────────┘

The coordinator runs in a background thread (NOT a child process). The
worker child processes are spawned by Coordinator._fill_slots(); the GUI
thread only signals via the threading.Event to ask for graceful shutdown.

All cross-thread updates go through self.after(0, fn) per the brief.
"""
from __future__ import annotations

import json
import os
import threading

import customtkinter as ctk

from ui import theme as T
from ui.widgets import SidebarButton

from ui.tabs.dashboard     import DashboardTab
from ui.tabs.accounts      import AccountsTab
from ui.tabs.follow_lists  import FollowListsTab
from ui.tabs.target_posts  import TargetPostsTab
from ui.tabs.dm_campaign   import DMCampaignTab
from ui.tabs.settings      import SettingsTab
from ui.tabs.variant_generator import VariantGeneratorTab
from ui.tabs.bio_gen       import BioGenTab
from ui.tabs.logs          import LogsTab


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS_FILE = os.path.join(ROOT, "accounts.txt")
PRESETS_DIR   = os.path.join(ROOT, "presets")
LOGS_DIR      = os.path.join(ROOT, "logs")

os.makedirs(PRESETS_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)

# Force CTk dark theme — we override most colors via theme.py anyway, but
# this keeps native widgets (scrollbars, menus) consistent.
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


# ─────────────────────────────────────────────────────────────────────────────
# Tab registry
# ─────────────────────────────────────────────────────────────────────────────

# (key, label, icon, tab_class) — order matches sidebar display order.
TABS = [
    ("dashboard",     "Dashboard",     "▦", DashboardTab),
    ("accounts",      "Accounts",      "👥", AccountsTab),
    ("follow_lists",  "Follow Lists",  "≡", FollowListsTab),
    ("target_posts",  "Targets",       "🎯", TargetPostsTab),
    ("dm_campaign",   "DM Campaign",   "✉", DMCampaignTab),
    ("settings",      "Settings",      "⚙", SettingsTab),
    ("variants",      "Variants",      "V", VariantGeneratorTab),
    ("bio_gen",       "Bio Generator", "✎", BioGenTab),
    ("logs",          "Logs",          "📜", LogsTab),
]


# ─────────────────────────────────────────────────────────────────────────────
# Main app window
# ─────────────────────────────────────────────────────────────────────────────

class App(ctk.CTk):
    POLL_MS = 5000  # how often to re-query the running count

    def __init__(self):
        super().__init__()
        self.title("InstaBot v1")
        self.geometry("1280x800")
        self.minsize(1024, 680)
        self.configure(fg_color=T.BG_DARK)

        # Multiple coordinators can run side-by-side, one per mode. Each
        # entry: {'thread': Thread, 'stop_event': Event, 'accounts': [...],
        # 'mode': 'normal'|'discovery'}. The accounts list is read by
        # _start_in_mode to enforce disjoint subsets (an account already
        # owned by one mode's coordinator is excluded from the other).
        self._coordinators: dict[str, dict] = {}

        # One-shot workers spawned by the UI tabs (mass-follow, mass-DM,
        # follower-scrape). Each entry tracks the multiprocessing.Process
        # AND a multiprocessing.Event the worker checks cooperatively so
        # Stop All can shut them down cleanly. Unlike Process.terminate(),
        # cooperative stop lets the worker's finally block call AdsPower
        # stop_browser — leaving Chrome orphaned is the alternative.
        # Entry shape: {process, stop_event, kind, account, started_at}
        self._one_shots: list[dict] = []

        self._tabs: dict[str, ctk.CTkFrame] = {}
        self._sidebar_buttons: dict[str, SidebarButton] = {}
        self._current_tab: str | None = None

        self._build()
        self._poll_status()

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_sidebar()
        self._build_tab_container()
        self._build_status_bar()

        # Default tab — open dashboard
        self._show_tab("dashboard")

    def _build_header(self):
        header = ctk.CTkFrame(
            self, fg_color=T.BG_CARD, corner_radius=0,
            height=T.HEADER_HEIGHT,
        )
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        header.grid_propagate(False)

        ctk.CTkLabel(
            header, text="InstaBot v1",
            font=T.FONT_TITLE, text_color=T.ACCENT,
        ).pack(side="left", padx=T.PAD_LG)

        # Right-side controls
        ctrl = ctk.CTkFrame(header, fg_color="transparent")
        ctrl.pack(side="right", padx=T.PAD_LG)

        self._dry_badge = ctk.CTkLabel(
            ctrl, text="", font=T.FONT_BODY_BOLD,
            text_color=T.STATUS_COOLDOWN,
        )
        self._dry_badge.pack(side="left", padx=T.PAD_SM)

        # Per-mode running counters. Separated so the user can see at a
        # glance "I have 2 normals + 1 discovery going" rather than a
        # single total that hides what's happening.
        self._normal_count_lbl = ctk.CTkLabel(
            ctrl, text="● Normal: 0",
            font=T.FONT_BODY, text_color=T.FG_SECONDARY,
        )
        self._normal_count_lbl.pack(side="left", padx=T.PAD_SM)

        self._discovery_count_lbl = ctk.CTkLabel(
            ctrl, text="● Discovery: 0",
            font=T.FONT_BODY, text_color=T.FG_SECONDARY,
        )
        self._discovery_count_lbl.pack(side="left", padx=T.PAD_SM)

        # Stop ALL — kills both coordinators if either is running.
        self._stop_btn = ctk.CTkButton(
            ctrl, text="⏹ Stop All", width=100, height=34,
            fg_color=T.DESTRUCTIVE, hover_color=T.DESTRUCTIVE_HOVER,
            text_color=T.FG_PRIMARY,
            corner_radius=T.RADIUS_SM,
            state="disabled", command=self._stop_all,
        )
        self._stop_btn.pack(side="left", padx=T.PAD_XS)

        # Two independent Start buttons, one per mode. Each only operates
        # on currently-selected accounts (Accounts tab checkboxes) and
        # only on accounts not already owned by the OTHER mode's
        # coordinator. Multiple Starts of the same mode extend that
        # coordinator's subset (currently: refuse re-Start of same mode
        # to keep the lifecycle simple).
        self._start_normal_btn = ctk.CTkButton(
            ctrl, text="▶ Start Normal", width=130, height=34,
            fg_color=T.SUCCESS, hover_color=T.SUCCESS_HOVER,
            text_color=T.FG_PRIMARY,
            corner_radius=T.RADIUS_SM,
            command=lambda: self._start_in_mode("normal"),
        )
        self._start_normal_btn.pack(side="left", padx=T.PAD_XS)

        self._start_discovery_btn = ctk.CTkButton(
            ctrl, text="▶ Start Discovery", width=150, height=34,
            fg_color=T.INFO, hover_color=T.INFO_HOVER,
            text_color=T.FG_PRIMARY,
            corner_radius=T.RADIUS_SM,
            command=lambda: self._start_in_mode("discovery"),
        )
        self._start_discovery_btn.pack(side="left", padx=T.PAD_XS)

    def _build_sidebar(self):
        sidebar = ctk.CTkFrame(
            self, fg_color=T.BG_SIDEBAR, corner_radius=0,
            width=T.SIDEBAR_WIDTH,
        )
        sidebar.grid(row=1, column=0, sticky="nsw")
        sidebar.grid_propagate(False)
        sidebar.grid_columnconfigure(0, weight=1)

        for key, label, icon, _cls in TABS:
            btn = SidebarButton(
                sidebar, text=label, icon=icon,
                command=lambda k=key: self._show_tab(k),
            )
            btn.pack(fill="x", padx=T.PAD_SM, pady=2)
            self._sidebar_buttons[key] = btn

        # Footer block — version / branding pinned to the bottom
        ctk.CTkLabel(
            sidebar, text="v1.0 — multi-account",
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
        ).pack(side="bottom", pady=T.PAD_MD)

    def _build_tab_container(self):
        """Stack all tabs in the same grid cell; show one via tkraise()."""
        self._tab_container = ctk.CTkFrame(self, fg_color=T.BG_PANEL)
        self._tab_container.grid(row=1, column=1, sticky="nsew")
        self._tab_container.grid_columnconfigure(0, weight=1)
        self._tab_container.grid_rowconfigure(0, weight=1)

        # Instantiate each tab. BioGenTab needs a settings_tab reference,
        # so create SettingsTab first and pass it in.
        settings_tab = None

        for key, _label, _icon, cls in TABS:
            kw = {}
            if cls is BioGenTab:
                kw["settings_tab"] = settings_tab
            try:
                frame = cls(self._tab_container, **kw)
            except TypeError:
                # Should not happen — but keep a clear failure signal if a
                # tab signature changes during refactor.
                raise
            frame.grid(row=0, column=0, sticky="nsew")
            self._tabs[key] = frame
            if cls is SettingsTab:
                settings_tab = frame  # used by BioGenTab when it's created

    def _build_status_bar(self):
        self._status_bar = ctk.CTkLabel(
            self, text="  Ready", anchor="w",
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
            fg_color=T.BG_CARD, height=22,
        )
        self._status_bar.grid(row=2, column=0, columnspan=2, sticky="ew")

    # ──────────────────────────────────────────────────────────────────
    # Tab switching
    # ──────────────────────────────────────────────────────────────────

    def _show_tab(self, key: str):
        if key not in self._tabs:
            return
        self._tabs[key].tkraise()
        self._current_tab = key
        for k, btn in self._sidebar_buttons.items():
            btn.set_active(k == key)
        # Wake the newly-shown tab so it does a fresh refresh shortly
        # after the user switches to it. We dispatch via after() rather
        # than calling synchronously — this avoids blocking the tab
        # switch itself, and importantly avoids blocking the initial
        # window paint when _show_tab fires during App.__init__.
        hook = getattr(self._tabs[key], "on_tab_shown", None)
        if callable(hook):
            self.after(30, lambda h=hook: self._safe_call(h))

    @staticmethod
    def _safe_call(fn):
        try:
            fn()
        except Exception:
            pass

    def is_current_tab(self, key: str) -> bool:
        """Tabs use this to skip heavy refresh work when they're hidden
        behind another tab. All tabs share the UI thread, and on startup
        all of them schedule polling loops — without this gate, a busy
        tab can starve the UI even when the user isn't looking at it."""
        return self._current_tab == key

    # ──────────────────────────────────────────────────────────────────
    # Start / stop
    # ──────────────────────────────────────────────────────────────────

    # ── multi-coordinator lifecycle ───────────────────────────────────

    def _start_in_mode(self, mode: str):
        """Spawn a coordinator for the selected accounts in `mode`.

        Rules:
          - Selection is read from the Accounts tab checkboxes
          - Accounts already owned by ANOTHER mode's coordinator are
            silently excluded — disjoint subsets are an invariant
          - Re-Starting the same mode while it's already running is
            refused with a hint (Stop first to change the subset)
        """
        from tkinter import messagebox

        if mode in self._coordinators:
            messagebox.showinfo(
                f"{mode.title()} already running",
                f"A {mode} coordinator is already running with "
                f"{len(self._coordinators[mode]['accounts'])} account(s). "
                f"Stop All first to change its selection.",
            )
            return

        accounts_tab: AccountsTab = self._tabs["accounts"]  # type: ignore
        selected = accounts_tab.get_selected_accounts()
        if not selected:
            messagebox.showwarning(
                "No accounts selected",
                "Tick at least one row's checkbox in the Accounts tab, "
                "then click Start.",
            )
            return

        # Exclude accounts already owned by the other mode's coordinator.
        owned_elsewhere = set()
        for m, c in self._coordinators.items():
            if m != mode:
                owned_elsewhere.update(c["accounts"])
        eligible = [a for a in selected if a["username"] not in owned_elsewhere]

        if not eligible:
            owned_list = ", ".join(f"@{u}" for u in sorted(owned_elsewhere))
            messagebox.showwarning(
                "All selected accounts are running",
                f"Every selected account is already managed by another "
                f"mode's coordinator: {owned_list}. Pick different accounts "
                f"or Stop All first.",
            )
            return

        if len(eligible) < len(selected):
            skipped = len(selected) - len(eligible)
            self._set_status(
                f"Skipped {skipped} account(s) already owned by the other mode"
            )

        # Apply settings (writes presets/active.json so child processes
        # pick them up when they import config.py).
        settings_tab: SettingsTab = self._tabs["settings"]  # type: ignore
        settings = settings_tab.get_settings()
        self._apply_settings(settings)
        self._dry_badge.configure(
            text="DRY RUN" if settings.get("dry_run") else ""
        )

        # Per-coordinator stop event + accounts subset. Stored in the
        # registry so _stop_all and _poll_status can find them.
        stop_event = threading.Event()
        subset = [a["username"] for a in eligible]

        thread = threading.Thread(
            target=self._run_coordinator,
            args=(mode, stop_event, subset),
            daemon=True,
        )
        self._coordinators[mode] = {
            "thread":     thread,
            "stop_event": stop_event,
            "accounts":   list(subset),
            "mode":       mode,
        }

        # Disable just THIS mode's Start button — the other mode can still
        # be started independently. Enable Stop All.
        self._set_start_btn_state(mode, "disabled")
        self._stop_btn.configure(state="normal")

        names = ", ".join(f"@{u}" for u in subset[:5])
        if len(subset) > 5:
            names += f", … (+{len(subset)-5})"
        self._set_status(
            f"Started {mode} coordinator on {len(subset)} account(s): {names}"
            + (" [DRY RUN]" if settings.get("dry_run") else "")
        )
        thread.start()

    def _stop_all(self):
        """Signal every active coordinator AND every one-shot worker to
        shut down. Coordinators clear themselves via _on_coordinator_done;
        one-shots are reaped by the polling loop once their processes
        exit. Stop is cooperative — workers finish their current action
        (so they get a chance to close the browser cleanly via AdsPower)
        before exiting."""
        anything = bool(self._coordinators) or bool(self._one_shots)
        if not anything:
            return
        self._set_status("Stopping all workers…")
        for c in self._coordinators.values():
            c["stop_event"].set()
        for w in self._one_shots:
            try:
                w["stop_event"].set()
            except Exception:
                pass
        self._stop_btn.configure(state="disabled")

    # ──────────────────────────────────────────────────────────────────
    # One-shot worker tracking (mass-follow, mass-DM, follower-scrape)
    # ──────────────────────────────────────────────────────────────────

    def register_one_shot(self, process, stop_event, kind: str, account: str):
        """Called by a tab right after it spawns a one-shot worker. The
        App owns the registry so Stop All can signal everything in one
        place, and the per-mode count tiles can include one-shots."""
        from datetime import datetime as _dt
        self._one_shots.append({
            "process":    process,
            "stop_event": stop_event,
            "kind":       kind,
            "account":    account,
            "started_at": _dt.utcnow(),
        })
        # Enable Stop All — there's now something to stop
        self._stop_btn.configure(state="normal")

    def get_running_one_shots(self, kind: str = None, account: str = None) -> list:
        """Filter helper used by tabs that want to know whether one of
        their one-shots is currently running for a given account.
        Returns the matching live entries (after a reap pass)."""
        self._reap_one_shots()
        out = []
        for w in self._one_shots:
            if kind and w["kind"] != kind:
                continue
            if account and w["account"] != account:
                continue
            out.append(w)
        return out

    def stop_one_shots(self, kind: str = None, account: str = None) -> int:
        """Signal stop_event on every one-shot matching the kind/account
        filter. Returns count signaled. Used by per-tab Stop buttons."""
        n = 0
        for w in self._one_shots:
            if kind and w["kind"] != kind:
                continue
            if account and w["account"] != account:
                continue
            try:
                w["stop_event"].set()
                n += 1
            except Exception:
                pass
        return n

    def _reap_one_shots(self):
        """Drop entries whose process has exited. Called from _poll_status
        so the registry stays accurate without a dedicated polling thread."""
        before = len(self._one_shots)
        self._one_shots = [w for w in self._one_shots if w["process"].is_alive()]
        if before and not self._one_shots and not self._coordinators:
            # Nothing left to stop — disable Stop All
            self._stop_btn.configure(state="disabled")

    def _run_coordinator(self, mode: str, stop_event: threading.Event,
                         subset: list):
        """Coordinator thread entry point. Imports inside the function so
        the UI can launch even if a backend dep is missing on import."""
        import data.db as db
        from coordinator import Coordinator

        db.init_db()
        db.load_accounts_from_file(ACCOUNTS_FILE)

        c = Coordinator(
            accounts_file=ACCOUNTS_FILE,
            batch_size=int(self._tabs["settings"].batch_size.get()),  # type: ignore
            stop_event=stop_event,
            mode=mode,
            accounts_subset=subset,
        )
        c.run()
        self.after(0, lambda: self._on_coordinator_done(mode))

    def _on_coordinator_done(self, mode: str):
        """Called on the UI thread when a coordinator's run loop exits.
        Removes it from the registry, re-enables that mode's Start button,
        toggles Stop All visibility based on remaining coordinators."""
        self._coordinators.pop(mode, None)
        self._set_start_btn_state(mode, "normal")
        if not self._coordinators:
            self._stop_btn.configure(state="disabled")
            self._set_status("All coordinators finished")
        else:
            still = ", ".join(self._coordinators.keys())
            self._set_status(f"{mode} finished — still running: {still}")

    def _set_start_btn_state(self, mode: str, state: str):
        """Enable/disable just the affected mode's Start button so the
        other mode can be started/stopped independently."""
        if mode == "normal":
            self._start_normal_btn.configure(state=state)
        elif mode == "discovery":
            self._start_discovery_btn.configure(state=state)

    # ──────────────────────────────────────────────────────────────────
    # Apply settings → runtime config
    # ──────────────────────────────────────────────────────────────────

    def _apply_settings(self, s: dict):
        """Patch in-process config module so the COORDINATOR thread sees the
        latest values immediately. Worker child processes re-read active.json
        when they import config.py — which SettingsTab.get_settings() already
        wrote to disk before we got here."""
        import config as _c

        _c.WARMUP_DURATION   = int(s.get("warmup_duration", 60)) * 60
        _c.WARMUP_LIKES_MIN  = int(s.get("warmup_likes_min", 2))
        _c.WARMUP_LIKES_MAX  = int(s.get("warmup_likes_max", 6))
        _c.WARMUP_MAX_FOLLOWS = int(s.get("warmup_max_follows", 8))

        _c.POST_CYCLE_MIN    = int(s.get("cycle_min", 180)) * 60
        _c.POST_CYCLE_MAX    = int(s.get("cycle_max", 360)) * 60
        if _c.POST_CYCLE_MIN > _c.POST_CYCLE_MAX:
            _c.POST_CYCLE_MIN, _c.POST_CYCLE_MAX = _c.POST_CYCLE_MAX, _c.POST_CYCLE_MIN

        _c.OUTREACH_COMMENTS_MIN = int(s.get("comments_min", 4))
        _c.OUTREACH_COMMENTS_MAX = int(s.get("comments_max", 6))
        _c.SCRAPE_INTERVAL_MIN_HOURS = int(s.get("scrape_min_hours", 4))
        _c.SCRAPE_INTERVAL_MAX_HOURS = int(s.get("scrape_max_hours", 8))

        _c.FOLLOW_BATCH_SIZE      = int(s.get("follow_batch", 20))
        _c.UNFOLLOW_AFTER_SECONDS = int(s.get("unfollow_hours", 2)) * 3600

        _c.BATCH_SIZE        = int(s.get("batch_size", 15))
        if s.get("adspower_api_key"):
            _c.ADSPOWER_API_KEY = s["adspower_api_key"]
        llm_key = s.get("grok_key") or s.get("gemini_key")
        if llm_key:
            _c.LLM_API_KEY = llm_key
            _c.GEMINI_API_KEY = llm_key
        _c.DRY_RUN = bool(s.get("dry_run", False))

        # Targets — accept @handle or full URL
        def _to_urls(raw):
            out = []
            for h in (raw or "").split(","):
                h = h.strip().lstrip("@")
                if not h:
                    continue
                out.append(h if h.startswith("http") else f"https://www.instagram.com/{h}/")
            return out

        if s.get("warmup_targets"):
            _c.WARMUP_TARGETS = _to_urls(s["warmup_targets"])
        if s.get("outreach_targets"):
            _c.OUTREACH_TARGETS = _to_urls(s["outreach_targets"])

    # ──────────────────────────────────────────────────────────────────
    # Status polling (running count, DRY badge)
    # ──────────────────────────────────────────────────────────────────

    def _poll_status(self):
        """Update the per-mode running counters. Normal-mode running count
        comes from DB (state='running' rows whose username is in the
        normal coordinator's subset). Discovery-mode count comes from the
        coordinator's registry directly — discovery workers never set
        state='running' (the mode is non-destructive)."""
        # Reap dead one-shots so per-tab "is my worker running?" checks
        # reflect actual current state.
        self._reap_one_shots()

        # Skip the DB hit entirely when nothing is running — the counters
        # are already zero and the DB query is the most expensive thing
        # this poll does. The Stop All button state still updates via
        # _reap_one_shots above and the per-mode start/stop handlers.
        if not self._coordinators and not self._one_shots:
            self.after(self.POLL_MS, self._poll_status)
            return

        try:
            import data.db as db
            db.init_db()
            rows = db.get_all_accounts()

            normal_subset = set(
                self._coordinators.get("normal", {}).get("accounts", []) or []
            )
            if "normal" in self._coordinators:
                normal_running = sum(
                    1 for r in rows
                    if (r.get("state") or "").lower() == "running"
                    and r["username"] in normal_subset
                )
            else:
                normal_running = 0

            # Discovery doesn't mutate state — count from the registry
            # (proxy: if the coordinator entry exists, count its subset
            # minus any that hit sleep/cooldown). Cheaper estimate: just
            # show the subset size as "expected to be running".
            discovery_subset = set(
                self._coordinators.get("discovery", {}).get("accounts", []) or []
            )
            if "discovery" in self._coordinators:
                # Count accounts in subset that aren't currently sleeping
                # or in cooldown — those are the ones a discovery worker
                # is actively scrolling for.
                discovery_running = sum(
                    1 for u in discovery_subset
                    if not db.is_in_sleep_window(u)
                    and not db.is_in_cooldown(u)
                )
            else:
                discovery_running = 0

            self._normal_count_lbl.configure(
                text=f"● Normal: {normal_running}",
                text_color=T.STATUS_ACTIVE if normal_running else T.FG_SECONDARY,
            )
            self._discovery_count_lbl.configure(
                text=f"● Discovery: {discovery_running}",
                text_color=T.INFO if discovery_running else T.FG_SECONDARY,
            )
        except Exception:
            pass
        self.after(self.POLL_MS, self._poll_status)

    def _set_status(self, msg: str):
        self._status_bar.configure(text=f"  {msg}")


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def launch():
    """Called from main.py's cmd_ui() and from `python ui/app.py` for testing."""
    app = App()
    app.mainloop()


if __name__ == "__main__":
    launch()
