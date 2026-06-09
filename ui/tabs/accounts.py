"""
Accounts tab — manage the per-account roster.

Every row reads its current state from the DB on each refresh tick (2s) so
the GUI stays in sync with the workers. Reset button flips the row back to
'pending' and clears retry_count + cooldown_until — used to recover from
verification or invalid states after the user fixes the underlying issue.
"""
from __future__ import annotations

import logging
import os
import threading

import customtkinter as ctk
from tkinter import filedialog, messagebox

import data.db as db
from ui import theme as T
from ui.widgets import Card, IconButton, IntEntry, PageHeader, StatusPill


def _format_sleep_window(start, dur) -> str:
    """Render a sleep window as 'HH:00 → HH:00 UTC'. Returns '—' when either
    value is missing (account hasn't been DB-loaded yet)."""
    if start is None or dur is None:
        return "—"
    end = (start + dur) % 24
    return f"{start:02d}:00 → {end:02d}:00 UTC"


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ACCOUNTS_FILE = os.path.join(ROOT, "accounts.txt")


class AccountsTab(ctk.CTkFrame):
    REFRESH_MS = 2000

    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        self._rows: list[dict] = []
        self._search_query = ""

        self._build()
        # Defer DB warmup + initial row load. db.load_accounts_from_file
        # does upserts for every account on disk and was a noticeable
        # blocker inside __init__ when many accounts were freshly imported
        # from AdsPower. Push it onto the Tk after() queue so the main
        # window paints first and the user gets visual feedback.
        self.after(40, self._initial_load)
        # Defer the polling loop too — without this every tab kicks off
        # its own poll cycle during the very first tk-update tick, all
        # contending for the UI thread.
        self.after(120, self._start_refresh)

    def _initial_load(self):
        try:
            db.init_db()
            db.load_accounts_from_file(ACCOUNTS_FILE)
        except Exception:
            pass
        self._load_from_file()

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        # Header
        header = PageHeader(
            self, "Accounts",
            "Manage Instagram accounts. State syncs live from the DB.",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        # Pull profiles directly from the AdsPower local API and tick which
        # to add — saves the user from manually transcribing names + IDs.
        IconButton(
            header.actions, text="↓ AdsPower",
            width=130, variant="accent",
            command=self._import_from_adspower,
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            header.actions, text="Import .txt",
            width=110, command=self._import,
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            header.actions, text="Export .txt",
            width=110, command=self._export,
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            header.actions, text="Clear All", width=90,
            variant="destructive", command=self._clear_all,
        ).pack(side="left", padx=T.PAD_XS)

        # Search bar + selection toolbar
        search_card = Card(self, title="")
        search_card.grid(row=1, column=0, sticky="ew",
                         padx=T.PAD_MD, pady=T.PAD_SM)
        ctk.CTkLabel(
            search_card.body, text="🔎",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))
        self._search = ctk.CTkEntry(
            search_card.body, width=240,
            placeholder_text="Filter by username or AdsPower ID",
            fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
        )
        self._search.pack(side="left", fill="x", expand=True)
        self._search.bind("<KeyRelease>", lambda e: self._on_search())

        # Selection helpers — operate on the currently-visible (filtered)
        # rows so users can search-then-select-all without picking up
        # hidden rows.
        IconButton(
            search_card.body, text="Select All",
            width=90, command=lambda: self._set_selection_all(True),
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            search_card.body, text="Select None",
            width=100, command=lambda: self._set_selection_all(False),
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            search_card.body, text="Invert",
            width=70, command=self._invert_selection,
        ).pack(side="left", padx=T.PAD_XS)
        self._selection_lbl = ctk.CTkLabel(
            search_card.body, text="0 selected",
            font=T.FONT_LABEL, text_color=T.STATUS_ACTIVE,
        )
        self._selection_lbl.pack(side="left", padx=T.PAD_MD)

        # Add-account form
        form = Card(self, title="Add account")
        form.grid(row=2, column=0, sticky="ew",
                  padx=T.PAD_MD, pady=T.PAD_SM)
        form.body.grid_columnconfigure(8, weight=1)

        labels = [
            ("Username",     "myaccount1"),
            ("AdsPower ID",  "abc123def"),
            ("Media Folder", r"C:\media\acc1"),
            ("Follow List",  "US Models"),
        ]
        self._form_entries = []
        for i, (lbl, ph) in enumerate(labels):
            ctk.CTkLabel(
                form.body, text=lbl,
                text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
            ).grid(row=0, column=i*2, padx=(0 if i == 0 else T.PAD_SM, T.PAD_XS),
                   pady=T.PAD_XS, sticky="w")
            e = ctk.CTkEntry(
                form.body, width=160, placeholder_text=ph,
                fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
            )
            e.grid(row=0, column=i*2+1, padx=T.PAD_XS, pady=T.PAD_XS)
            self._form_entries.append(e)

        IconButton(
            form.body, text="📁", width=32,
            command=self._browse_form_media,
        ).grid(row=0, column=8, padx=T.PAD_XS, sticky="w")
        IconButton(
            form.body, text="+ Add", width=80, variant="success",
            command=self._add_from_form,
        ).grid(row=0, column=10, padx=T.PAD_SM)

        # List
        list_card = Card(self, title="")
        list_card.grid(row=3, column=0, sticky="nsew",
                       padx=T.PAD_MD, pady=(T.PAD_SM, T.PAD_MD))

        # Column header
        cols = ctk.CTkFrame(list_card.body, fg_color=T.BG_CARD_2,
                            corner_radius=T.RADIUS_SM)
        cols.pack(fill="x")
        # First column is the per-row Select checkbox. The empty label is
        # intentional — we put a "select all" master checkbox there at the
        # bottom of _build via _add_select_master().
        for col, w in [
            ("",             30),    # checkbox column
            ("#",            35),
            ("Username",     130),
            ("AdsPower ID",  115),
            ("Media",        150),
            ("Follow List",  95),
            ("Status",       100),
            ("Sleep (UTC)",  165),
            ("",             120),
        ]:
            ctk.CTkLabel(
                cols, text=col,
                font=T.FONT_BODY_BOLD,
                text_color=T.FG_SECONDARY,
                width=w, anchor="w",
            ).pack(side="left", padx=T.PAD_XS, pady=T.PAD_XS)

        self._scroll = ctk.CTkScrollableFrame(list_card.body, fg_color="transparent")
        self._scroll.pack(fill="both", expand=True, pady=(T.PAD_SM, 0))

        self._count_lbl = ctk.CTkLabel(
            list_card.body, text="0 accounts",
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
        )
        self._count_lbl.pack(anchor="e", pady=(T.PAD_SM, 0))

    # ──────────────────────────────────────────────────────────────────
    # Form actions
    # ──────────────────────────────────────────────────────────────────

    def _browse_form_media(self):
        folder = filedialog.askdirectory(title="Select media folder")
        if folder:
            self._form_entries[2].delete(0, "end")
            self._form_entries[2].insert(0, folder)

    def _add_from_form(self):
        usr = self._form_entries[0].get().strip().lstrip("@")
        ads = self._form_entries[1].get().strip()
        mf  = self._form_entries[2].get().strip()
        fl  = self._form_entries[3].get().strip()
        if not usr or not ads:
            messagebox.showwarning(
                "Missing fields",
                "Username and AdsPower ID are required",
            )
            return
        if any(r["username"] == usr for r in self._rows):
            messagebox.showwarning("Duplicate", f"@{usr} is already in the list")
            return
        self._rows.append({
            "username": usr, "adspower_id": ads,
            "media_folder": mf, "follow_list": fl,
            "state": "pending",
        })
        for e in self._form_entries:
            e.delete(0, "end")
        self._save_to_file()
        self._render_rows()

    # ──────────────────────────────────────────────────────────────────
    # Row rendering
    # ──────────────────────────────────────────────────────────────────

    def _render_rows(self):
        for w in self._scroll.winfo_children():
            w.destroy()

        q = (self._search_query or "").lower()
        visible = [
            r for r in self._rows
            if not q or q in r["username"].lower() or q in r["adspower_id"].lower()
        ]

        for i, r in enumerate(visible, 1):
            self._render_row(i, r)

        self._count_lbl.configure(
            text=f"{len(visible)} of {len(self._rows)} accounts" if q else
                 f"{len(self._rows)} accounts"
        )

    def _render_row(self, idx: int, r: dict):
        bg = T.BG_CARD if idx % 2 == 0 else T.BG_CARD_2
        row = ctk.CTkFrame(self._scroll, fg_color=bg, corner_radius=T.RADIUS_SM)
        row.pack(fill="x", pady=1)

        # ── Selection checkbox ────────────────────────────────────────
        # Drives which accounts a Start click in the header picks up.
        # Default unchecked — explicit selection is safer than "everything
        # runs by default" (especially with two modes available).
        if "_selected_var" not in r:
            r["_selected_var"] = ctk.BooleanVar(value=False)
        cb = ctk.CTkCheckBox(
            row, text="", width=24, variable=r["_selected_var"],
            checkbox_width=18, checkbox_height=18,
            fg_color=T.ACCENT, hover_color=T.ACCENT_HOVER,
            border_color=T.BORDER_FOCUS,
        )
        cb.pack(side="left", padx=(T.PAD_SM, 0))
        r["_checkbox"] = cb

        ctk.CTkLabel(
            row, text=str(idx), width=35,
            font=T.FONT_BODY, text_color=T.FG_SECONDARY,
        ).pack(side="left", padx=T.PAD_XS)

        ctk.CTkLabel(
            row, text=f"@{r['username']}", width=130, anchor="w",
            font=T.FONT_BODY, text_color=T.FG_PRIMARY,
        ).pack(side="left", padx=T.PAD_XS)

        ctk.CTkLabel(
            row, text=r["adspower_id"], width=115, anchor="w",
            font=T.FONT_BODY, text_color=T.FG_SECONDARY,
        ).pack(side="left", padx=T.PAD_XS)

        # Media folder — basename only, label is clickable to open
        mf_text = os.path.basename(r.get("media_folder", "")) or "—"
        mf = ctk.CTkLabel(
            row, text=mf_text, width=130, anchor="w",
            font=T.FONT_SMALL, text_color=T.INFO, cursor="hand2",
        )
        mf.pack(side="left", padx=T.PAD_XS)
        IconButton(
            row, text="📁", width=28,
            command=lambda u=r["username"]: self._browse_row_media(u),
        ).pack(side="left")

        ctk.CTkLabel(
            row, text=r.get("follow_list") or "—", width=95, anchor="w",
            font=T.FONT_SMALL, text_color=T.STATUS_COOLDOWN,
        ).pack(side="left", padx=T.PAD_XS)

        pill = StatusPill(row, state=r.get("state", "pending"))
        pill.pack(side="left", padx=T.PAD_XS)
        r["_pill"] = pill

        # ── Sleep window label + edit button ───────────────────────────
        # Label shows the current UTC window ("18:00 → 01:00 UTC"). Edit
        # button opens a small modal that writes the new window to DB.
        # The DB change takes effect on the next worker spawn — active
        # workers don't pick up the new window mid-session.
        sleep_text = _format_sleep_window(
            r.get("sleep_start_hour"), r.get("sleep_duration_hours")
        )
        sleep_lbl = ctk.CTkLabel(
            row, text=sleep_text, width=130, anchor="w",
            font=T.FONT_SMALL, text_color=T.STATUS_WARMUP,
        )
        sleep_lbl.pack(side="left", padx=T.PAD_XS)
        r["_sleep_label"] = sleep_lbl
        IconButton(
            row, text="✎", width=32,
            command=lambda u=r["username"]: self._edit_sleep_window(u),
        ).pack(side="left")

        IconButton(
            row, text="Reset", width=58, variant="success",
            command=lambda u=r["username"]: self._reset_account(u),
        ).pack(side="right", padx=T.PAD_XS, pady=T.PAD_XS)
        IconButton(
            row, text="✕", width=36, variant="destructive",
            command=lambda u=r["username"]: self._remove(u),
        ).pack(side="right", padx=T.PAD_XS, pady=T.PAD_XS)

    # ──────────────────────────────────────────────────────────────────
    # Per-row actions
    # ──────────────────────────────────────────────────────────────────

    def _browse_row_media(self, username):
        folder = filedialog.askdirectory(
            title=f"Select media folder for @{username}",
        )
        if not folder:
            return
        for r in self._rows:
            if r["username"] == username:
                r["media_folder"] = folder
                break
        self._save_to_file()
        self._render_rows()

    def _reset_account(self, username):
        db.init_db()
        db.update_account(
            username, state="pending", notes="reset from UI",
            retry_count=0, cooldown_until=None,
            warmup_done=0, setup_done=0, warmup_start=None,
        )
        for r in self._rows:
            if r["username"] == username:
                r["state"] = "pending"
                if r.get("_pill"):
                    r["_pill"].set_state("pending")
                break

    def _remove(self, username):
        if not messagebox.askyesno(
            "Remove",
            f"Remove @{username} from the list and DB? "
            "(target_posts and scraped_users for this account will also be deleted)",
        ):
            return
        db.init_db()
        db.remove_account(username)
        self._rows = [r for r in self._rows if r["username"] != username]
        self._save_to_file()
        self._render_rows()

    # ──────────────────────────────────────────────────────────────────
    # Search
    # ──────────────────────────────────────────────────────────────────

    def _on_search(self):
        self._search_query = self._search.get().strip()
        self._render_rows()

    # ──────────────────────────────────────────────────────────────────
    # AdsPower import — pull profiles from the local API
    # ──────────────────────────────────────────────────────────────────

    def _import_from_adspower(self):
        """Open the AdsPower import modal. The dialog fetches the profile
        list on a background thread, shows checkboxes, and calls
        _on_adspower_import with the selected profile dicts."""
        AdsPowerImportDialog(self, on_import=self._on_adspower_import)

    def _on_adspower_import(self, selected_profiles: list):
        """Called by the dialog with a list of AdsPower profile dicts.
        Each dict at minimum has user_id and name; we use those (plus
        optional 'username' field if AdsPower has site credentials
        recorded) to build new Account rows.

        Skips any profile whose user_id is already in self._rows so
        re-running the import is a no-op for already-loaded profiles.
        """
        existing_ids = {r["adspower_id"] for r in self._rows}
        existing_usernames = {r["username"].lower() for r in self._rows}
        added = 0
        skipped = 0

        for prof in selected_profiles:
            ads_id = (prof.get("user_id") or "").strip()
            if not ads_id:
                continue
            if ads_id in existing_ids:
                skipped += 1
                continue

            # Prefer AdsPower's 'username' field (site-specific username
            # the user filled in when creating the profile). Fall back to
            # the profile's display 'name'. If both are missing or the
            # name is a duplicate, generate a unique stub from the ID.
            uname = (prof.get("username") or "").strip().lstrip("@")
            if not uname:
                uname = (prof.get("name") or "").strip().lstrip("@")
            if not uname:
                uname = f"profile_{ads_id[:8]}"
            # Strip any chars that would break the CSV (commas, newlines)
            uname = uname.replace(",", "_").replace("\n", "_").replace("\r", "_")

            base = uname
            counter = 2
            while uname.lower() in existing_usernames:
                uname = f"{base}_{counter}"
                counter += 1
            existing_usernames.add(uname.lower())

            self._rows.append({
                "username": uname,
                "adspower_id": ads_id,
                "media_folder": "",
                "follow_list": "",
                "state": "pending",
            })
            existing_ids.add(ads_id)
            added += 1

        if added == 0:
            messagebox.showinfo(
                "Nothing imported",
                f"All {skipped} selected profile(s) were already in the list."
                if skipped else
                "No profiles imported."
            )
            return

        # Persist and let db.load_accounts_from_file populate sleep
        # windows on the new rows (it derives them deterministically
        # from hash(username) so first-render shows them populated).
        self._save_to_file()
        try:
            db.init_db()
            db.load_accounts_from_file(ACCOUNTS_FILE)
        except Exception:
            pass

        # Re-load the rows from DB so sleep_start_hour / sleep_duration
        # are populated on the new rows. _load_from_file is idempotent —
        # it skips rows already in self._rows.
        self._render_rows()
        # Pull fresh DB values onto the rows we just added
        self._refresh_states()

        msg = f"Added {added} new account(s) from AdsPower"
        if skipped:
            msg += f" ({skipped} already in the list, skipped)"
        messagebox.showinfo("Imported", msg)

    # ──────────────────────────────────────────────────────────────────
    # File I/O
    # ──────────────────────────────────────────────────────────────────

    def _import(self):
        path = filedialog.askopenfilename(
            filetypes=[("Text files", "*.txt"), ("All", "*.*")],
        )
        if not path:
            return
        imported = 0
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 2:
                    continue
                usr = parts[0].lstrip("@")
                if any(r["username"] == usr for r in self._rows):
                    continue
                self._rows.append({
                    "username": usr,
                    "adspower_id": parts[1],
                    "media_folder": parts[2] if len(parts) > 2 else "",
                    "follow_list":  parts[3] if len(parts) > 3 else "",
                    "state": "pending",
                })
                imported += 1
        self._save_to_file()
        self._render_rows()
        messagebox.showinfo("Imported", f"Added {imported} accounts")

    def _export(self):
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("Text files", "*.txt")],
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write("# username,adspower_id,media_folder,follow_list\n")
            for r in self._rows:
                f.write(
                    f"{r['username']},{r['adspower_id']},"
                    f"{r.get('media_folder','')},{r.get('follow_list','')}\n"
                )
        messagebox.showinfo("Exported", f"Saved {len(self._rows)} accounts")

    def _clear_all(self):
        if not messagebox.askyesno(
            "Clear all",
            "Remove all accounts from the list? "
            "(this also wipes their DB rows)",
        ):
            return
        db.init_db()
        for r in self._rows:
            db.remove_account(r["username"])
        self._rows.clear()
        self._save_to_file()
        self._render_rows()

    def _save_to_file(self):
        with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
            f.write("# username,adspower_id,media_folder,follow_list\n")
            for r in self._rows:
                f.write(
                    f"{r['username']},{r['adspower_id']},"
                    f"{r.get('media_folder','')},{r.get('follow_list','')}\n"
                )

    def _load_from_file(self):
        if not os.path.exists(ACCOUNTS_FILE):
            return

        # Pull DB-side info (state + sleep window) so the first render shows
        # accurate values. __init__ already called db.load_accounts_from_file,
        # so every account in accounts.txt should have a DB row by now.
        try:
            db.init_db()
            db_rows = {r["username"]: r for r in db.get_all_accounts()}
        except Exception:
            db_rows = {}

        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 2:
                    continue
                usr = parts[0].lstrip("@")
                if any(r["username"] == usr for r in self._rows):
                    continue

                rec = db_rows.get(usr, {})
                self._rows.append({
                    "username": usr,
                    "adspower_id": parts[1],
                    "media_folder": parts[2] if len(parts) > 2 else "",
                    "follow_list":  parts[3] if len(parts) > 3 else "",
                    "state": rec.get("state", "pending"),
                    "sleep_start_hour":     rec.get("sleep_start_hour"),
                    "sleep_duration_hours": rec.get("sleep_duration_hours"),
                })
        self._render_rows()

    # ──────────────────────────────────────────────────────────────────
    # Live state refresh from DB
    # ──────────────────────────────────────────────────────────────────

    def _start_refresh(self):
        # Selection-count is cheap (in-memory) — always update it so the
        # header counter stays live even when this tab is hidden.
        self._update_selection_count()
        # The state refresh is the heavier path (DB read + potential
        # widget reconfigure). Skip it when the tab is hidden — switching
        # back to the tab triggers a one-off refresh via on_tab_shown.
        try:
            app = self.winfo_toplevel()
            is_visible = (
                getattr(app, "is_current_tab", None)
                and app.is_current_tab("accounts")
            )
        except Exception:
            is_visible = True
        if is_visible:
            self._refresh_states()
        self.after(self.REFRESH_MS, self._start_refresh)

    def on_tab_shown(self):
        """Force a refresh when the user switches to this tab."""
        try:
            self._refresh_states()
            self._update_selection_count()
        except Exception:
            pass

    def _refresh_states(self):
        try:
            db.init_db()
            db_rows = {r["username"]: r for r in db.get_all_accounts()}
            for r in self._rows:
                rec = db_rows.get(r["username"])
                if not rec:
                    continue

                # State pill
                new_state = rec.get("state", "pending")
                if new_state != r.get("state"):
                    r["state"] = new_state
                    if r.get("_pill"):
                        r["_pill"].set_state(new_state)

                # Sleep window label — refreshed in case the user (or another
                # tool) updated the DB outside this tab. Compares both values
                # so we don't redraw on every tick if nothing changed.
                new_start = rec.get("sleep_start_hour")
                new_dur   = rec.get("sleep_duration_hours")
                if (new_start != r.get("sleep_start_hour")
                        or new_dur != r.get("sleep_duration_hours")):
                    r["sleep_start_hour"] = new_start
                    r["sleep_duration_hours"] = new_dur
                    if r.get("_sleep_label"):
                        r["_sleep_label"].configure(
                            text=_format_sleep_window(new_start, new_dur)
                        )
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────
    # Sleep window editor
    # ──────────────────────────────────────────────────────────────────

    def _edit_sleep_window(self, username: str):
        """Open the SleepWindowDialog for one row. The dialog writes to DB
        on Apply; we then patch the local row dict + label so the user sees
        the change instantly without waiting for the 2s refresh tick."""
        row = next((r for r in self._rows if r["username"] == username), None)
        if not row:
            return

        def _on_save(new_start: int, new_dur: int):
            row["sleep_start_hour"] = new_start
            row["sleep_duration_hours"] = new_dur
            if row.get("_sleep_label"):
                row["_sleep_label"].configure(
                    text=_format_sleep_window(new_start, new_dur)
                )

        SleepWindowDialog(
            self, username=username,
            start_hour=row.get("sleep_start_hour") or 0,
            duration=row.get("sleep_duration_hours") or 7,
            on_save=_on_save,
        )

    # ──────────────────────────────────────────────────────────────────
    # Public accessors used by app.py
    # ──────────────────────────────────────────────────────────────────

    def get_accounts(self) -> list:
        """All accounts in the table (selected or not). Kept for back-compat
        — most callers should use get_selected_accounts() instead."""
        return [
            {"username": r["username"],
             "adspower_id": r["adspower_id"],
             "media_folder": r.get("media_folder", ""),
             "follow_list": r.get("follow_list", "")}
            for r in self._rows
        ]

    def get_selected_accounts(self) -> list:
        """Only the rows with the checkbox ticked. This is what the App's
        Start buttons read to decide which accounts get a worker."""
        out = []
        for r in self._rows:
            var = r.get("_selected_var")
            if var and var.get():
                out.append({
                    "username": r["username"],
                    "adspower_id": r["adspower_id"],
                    "media_folder": r.get("media_folder", ""),
                    "follow_list": r.get("follow_list", ""),
                })
        return out

    # ──────────────────────────────────────────────────────────────────
    # Selection helpers
    # ──────────────────────────────────────────────────────────────────

    def _set_selection_all(self, value: bool):
        """Set every VISIBLE row's checkbox to value. Hidden rows (filtered
        by search) are untouched — search-then-select-all is a common
        idiom we want to support."""
        q = (self._search_query or "").lower()
        for r in self._rows:
            if q and (q not in r["username"].lower()
                      and q not in r["adspower_id"].lower()):
                continue
            var = r.get("_selected_var")
            if var:
                var.set(value)
        self._update_selection_count()

    def _invert_selection(self):
        q = (self._search_query or "").lower()
        for r in self._rows:
            if q and (q not in r["username"].lower()
                      and q not in r["adspower_id"].lower()):
                continue
            var = r.get("_selected_var")
            if var:
                var.set(not var.get())
        self._update_selection_count()

    def _update_selection_count(self):
        n = sum(1 for r in self._rows
                if r.get("_selected_var") and r["_selected_var"].get())
        if hasattr(self, "_selection_lbl"):
            self._selection_lbl.configure(
                text=f"{n} selected",
                text_color=T.STATUS_ACTIVE if n else T.FG_MUTED,
            )


# ═════════════════════════════════════════════════════════════════════════════
#  SleepWindowDialog
# ═════════════════════════════════════════════════════════════════════════════

class SleepWindowDialog(ctk.CTkToplevel):
    """Modal editor for one account's UTC sleep window.

    Writes directly to `accounts.sleep_start_hour` / `sleep_duration_hours`
    on Apply. Doesn't touch the running worker — sleep windows are read on
    worker entry, so the new window only applies to the NEXT spawn. The
    coordinator's slot-fill loop also re-evaluates each tick, so a window
    that puts the account into sleep right now will see them skipped on
    the next coordinator poll.

    A live preview at the bottom shows the resulting window so users can
    sanity-check wrap-around cases (e.g. start=22, dur=8 → 22:00 → 06:00).

    Defaults:
      - Start hour: 0-23 (clamped)
      - Duration:   1-12 (we don't allow longer windows — the brief asks
                          for 6-9h and >12h would be unusual)
    """

    def __init__(self, parent, username: str, start_hour: int = 0,
                 duration: int = 7, on_save=None):
        super().__init__(parent)
        self.title(f"Sleep window — @{username}")
        self.configure(fg_color=T.BG_PANEL)
        self.geometry("440x320")
        self.resizable(False, False)

        # Modal-ish: become a transient child of the main window, grab focus.
        try:
            self.transient(parent.winfo_toplevel())
            self.grab_set()
        except Exception:
            pass

        self._username = username
        self._on_save = on_save

        # ── Header ─────────────────────────────────────────────────────
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=T.PAD_LG, pady=(T.PAD_LG, T.PAD_XS))
        ctk.CTkLabel(
            header, text=f"Sleep window — @{username}",
            font=T.FONT_SECTION, text_color=T.ACCENT,
        ).pack(anchor="w")
        ctk.CTkLabel(
            header,
            text=(
                "All times are UTC. Windows can wrap midnight "
                "(e.g. 22:00 → 06:00). Takes effect on the next worker "
                "spawn — restart Stop/Start to apply immediately."
            ),
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
            wraplength=400, justify="left",
        ).pack(anchor="w", pady=(T.PAD_XS, 0))

        # ── Editor ─────────────────────────────────────────────────────
        form = ctk.CTkFrame(
            self, fg_color=T.BG_CARD, corner_radius=T.RADIUS_MD,
        )
        form.pack(fill="x", padx=T.PAD_LG, pady=T.PAD_MD)

        self._start = IntEntry(
            form, "Start hour (UTC, 0-23)",
            default=str(int(start_hour) if start_hour is not None else 0),
            width=140,
        )
        self._start.pack(side="left", padx=T.PAD_MD, pady=T.PAD_MD)

        self._dur = IntEntry(
            form, "Duration (hours, 1-12)",
            default=str(int(duration) if duration is not None else 7),
            width=140,
        )
        self._dur.pack(side="left", padx=T.PAD_MD, pady=T.PAD_MD)

        # Bind to KeyRelease for live preview updates
        self._start.entry.bind("<KeyRelease>", lambda _e: self._update_preview())
        self._dur.entry.bind("<KeyRelease>", lambda _e: self._update_preview())

        # ── Preview ────────────────────────────────────────────────────
        self._preview = ctk.CTkLabel(
            self, text="", font=T.FONT_BODY_BOLD,
            text_color=T.STATUS_ACTIVE,
        )
        self._preview.pack(anchor="w", padx=T.PAD_LG, pady=(0, T.PAD_SM))
        self._update_preview()

        # ── Buttons ────────────────────────────────────────────────────
        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=T.PAD_LG, pady=(0, T.PAD_LG))
        IconButton(
            btns, text="Apply", width=100, variant="accent",
            command=self._apply,
        ).pack(side="right", padx=T.PAD_XS)
        IconButton(
            btns, text="Cancel", width=100,
            command=self.destroy,
        ).pack(side="right", padx=T.PAD_XS)

        # Focus the start-hour entry so the user can type immediately
        try:
            self._start.entry.focus_set()
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────

    def _read_values(self):
        """Return (start, dur, valid). Invalid means out-of-range or empty."""
        try:
            start = self._start.get()
            dur = self._dur.get()
        except Exception:
            return (None, None, False)
        valid = (
            isinstance(start, int) and isinstance(dur, int)
            and 0 <= start <= 23 and 1 <= dur <= 12
        )
        return (start, dur, valid)

    def _update_preview(self):
        start, dur, valid = self._read_values()
        if valid:
            self._preview.configure(
                text=f"Window: {_format_sleep_window(start, dur)}  ({dur}h)",
                text_color=T.STATUS_ACTIVE,
            )
        else:
            self._preview.configure(
                text="Invalid — start must be 0-23, duration 1-12",
                text_color=T.STATUS_ERROR,
            )

    def _apply(self):
        start, dur, valid = self._read_values()
        if not valid:
            messagebox.showwarning(
                "Invalid",
                "Start must be between 0 and 23.\nDuration must be between 1 and 12.",
            )
            return

        try:
            db.init_db()
            db.update_account(
                self._username,
                sleep_start_hour=start,
                sleep_duration_hours=dur,
                notes=f"sleep window manually set: {start:02d}:00+{dur}h",
            )
        except Exception as e:
            messagebox.showerror("Save failed", str(e))
            return

        if self._on_save:
            try:
                self._on_save(start, dur)
            except Exception:
                pass
        self.destroy()


# ═════════════════════════════════════════════════════════════════════════════
#  AdsPowerImportDialog
# ═════════════════════════════════════════════════════════════════════════════

class AdsPowerImportDialog(ctk.CTkToplevel):
    """Modal dialog that lists AdsPower profiles for the user to check and
    import as bot accounts.

    Lifecycle:
      1. Dialog opens immediately, shows "Fetching profiles…"
      2. Background thread calls AdsPowerManager.list_profiles() — paginated
         under the hood so big AdsPower libraries (hundreds of profiles)
         all come through
      3. On success, list renders with one row per profile + a checkbox
      4. User filters/searches, ticks, clicks Import Selected
      5. on_import callback receives the selected profile dicts; the
         AccountsTab does the actual de-dup + insert work

    Error handling: if the AdsPower API is unreachable or returns empty,
    we show a status line in red rather than crashing. The user can fix
    AdsPower (open the app, start the API, set the key in Settings) then
    click ↻ to retry without re-opening the dialog.
    """

    def __init__(self, parent, on_import):
        super().__init__(parent)
        self.title("Import from AdsPower")
        self.configure(fg_color=T.BG_PANEL)
        self.geometry("640x560")
        self.minsize(500, 400)

        try:
            self.transient(parent.winfo_toplevel())
            self.grab_set()
        except Exception:
            pass

        self._on_import = on_import
        self._profiles: list = []
        # list of {'profile': dict, 'var': ctk.BooleanVar} — repopulated
        # on every _render_list call so search filtering works.
        self._profile_rows: list = []

        # ── Header ─────────────────────────────────────────────────────
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=T.PAD_LG, pady=(T.PAD_LG, T.PAD_XS))
        ctk.CTkLabel(
            header, text="Import accounts from AdsPower",
            font=T.FONT_SECTION, text_color=T.ACCENT,
        ).pack(anchor="w")
        ctk.CTkLabel(
            header,
            text=(
                "Pick which AdsPower profiles to add as accounts. Profiles "
                "already in the list (matched by AdsPower ID) are skipped. "
                "The 'Username' shown comes from the profile's `username` "
                "field, falling back to `name`. You can edit it in the "
                "row after import."
            ),
            font=T.FONT_SMALL, text_color=T.FG_MUTED,
            wraplength=560, justify="left",
        ).pack(anchor="w", pady=(T.PAD_XS, 0))

        # ── Filter / actions bar ──────────────────────────────────────
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=T.PAD_LG, pady=T.PAD_SM)

        ctk.CTkLabel(
            bar, text="🔎",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))
        self._search = ctk.CTkEntry(
            bar, placeholder_text="Filter by name / ID / username",
            fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
        )
        self._search.pack(side="left", fill="x", expand=True)
        self._search.bind("<KeyRelease>", lambda _e: self._render_list())

        IconButton(
            bar, text="Select All", width=90,
            command=lambda: self._set_all_selection(True),
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            bar, text="None", width=70,
            command=lambda: self._set_all_selection(False),
        ).pack(side="left", padx=T.PAD_XS)
        IconButton(
            bar, text="↻", width=32,
            command=self._fetch,
        ).pack(side="left", padx=T.PAD_XS)

        # ── Status line ────────────────────────────────────────────────
        self._status_lbl = ctk.CTkLabel(
            self, text="Fetching profiles…",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL, anchor="w",
        )
        self._status_lbl.pack(fill="x", padx=T.PAD_LG, pady=T.PAD_XS)

        # ── Profile list (scrollable) ──────────────────────────────────
        list_card = ctk.CTkFrame(
            self, fg_color=T.BG_CARD, corner_radius=T.RADIUS_MD,
        )
        list_card.pack(fill="both", expand=True,
                       padx=T.PAD_LG, pady=T.PAD_SM)
        self._list_scroll = ctk.CTkScrollableFrame(
            list_card, fg_color="transparent",
        )
        self._list_scroll.pack(fill="both", expand=True,
                               padx=T.PAD_SM, pady=T.PAD_SM)

        # ── Footer buttons ────────────────────────────────────────────
        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=T.PAD_LG, pady=T.PAD_MD)
        IconButton(
            btns, text="Cancel", width=100,
            command=self.destroy,
        ).pack(side="right", padx=T.PAD_XS)
        self._import_btn = IconButton(
            btns, text="Import Selected", width=160, variant="accent",
            command=self._import_selected,
        )
        self._import_btn.pack(side="right", padx=T.PAD_XS)
        self._import_btn.configure(state="disabled")

        # Kick off the initial fetch
        self._fetch()

    # ──────────────────────────────────────────────────────────────────
    # Fetch (background thread)
    # ──────────────────────────────────────────────────────────────────

    def _fetch(self):
        """Spawn a background thread to call AdsPowerManager.list_profiles().
        On completion, marshal back to the UI thread via self.after."""
        self._status_lbl.configure(
            text="Fetching profiles from AdsPower…",
            text_color=T.FG_SECONDARY,
        )
        # Clear the list while fetching so the user sees stale data won't
        # be re-imported by accident.
        for w in self._list_scroll.winfo_children():
            w.destroy()
        self._profile_rows = []
        self._import_btn.configure(state="disabled")

        def _worker():
            error = None
            profiles: list = []
            try:
                # AdsPowerManager picks up the URL + API key from config at
                # construction time. We use a dedicated logger so its
                # warnings don't show up in per-account log files.
                from browser.adspower import AdsPowerManager
                mgr = AdsPowerManager(log=logging.getLogger("adspower-import"))
                profiles = mgr.list_profiles()
            except Exception as e:
                error = str(e)
            self.after(0, lambda: self._on_fetched(profiles, error))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_fetched(self, profiles: list, error: str | None):
        if error:
            self._status_lbl.configure(
                text=f"AdsPower error: {error[:120]}",
                text_color=T.STATUS_ERROR,
            )
            return
        if not profiles:
            self._status_lbl.configure(
                text=(
                    "No profiles returned. Check that AdsPower is running, "
                    "the local API is enabled (Settings → Local API), and "
                    "the API key in the Settings tab matches AdsPower's key."
                ),
                text_color=T.STATUS_COOLDOWN,
            )
            return

        self._profiles = profiles
        self._status_lbl.configure(
            text=f"Found {len(profiles)} profile(s). Tick the ones to import.",
            text_color=T.STATUS_ACTIVE,
        )
        self._import_btn.configure(state="normal")
        self._render_list()

    # ──────────────────────────────────────────────────────────────────
    # Render
    # ──────────────────────────────────────────────────────────────────

    def _render_list(self):
        """(Re-)render the profile checklist. Preserves checkbox state for
        rows still visible after a search filter change — but rebuilt rows
        get a fresh BooleanVar so search-then-uncheck doesn't carry state
        across filter passes. Acceptable trade-off given the simplicity
        of the dialog."""
        # Snapshot current selection so search doesn't lose ticks
        prior_selection = {
            r["profile"].get("user_id"): r["var"].get()
            for r in self._profile_rows
        }

        for w in self._list_scroll.winfo_children():
            w.destroy()
        self._profile_rows = []

        q = (self._search.get() or "").strip().lower()
        # Filter against name / user_id / username
        visible = [
            p for p in self._profiles
            if not q
            or q in (p.get("name") or "").lower()
            or q in (p.get("user_id") or "").lower()
            or q in (p.get("username") or "").lower()
            or q in (p.get("remark") or "").lower()
        ]

        if not visible:
            ctk.CTkLabel(
                self._list_scroll, text="(no matches)",
                text_color=T.FG_MUTED, font=T.FONT_LABEL,
            ).pack(pady=T.PAD_MD)
            return

        for i, prof in enumerate(visible):
            user_id = prof.get("user_id", "") or ""
            name = (prof.get("name") or "").strip() or "(unnamed)"
            username = (prof.get("username") or "").strip()
            remark = (prof.get("remark") or "").strip()

            bg = T.BG_CARD_2 if i % 2 == 0 else T.BG_CARD
            row = ctk.CTkFrame(
                self._list_scroll, fg_color=bg,
                corner_radius=T.RADIUS_SM,
            )
            row.pack(fill="x", pady=1)

            var = ctk.BooleanVar(value=prior_selection.get(user_id, False))
            cb = ctk.CTkCheckBox(
                row, text="", width=24, variable=var,
                checkbox_width=18, checkbox_height=18,
                fg_color=T.ACCENT, hover_color=T.ACCENT_HOVER,
                border_color=T.BORDER_FOCUS,
            )
            cb.pack(side="left", padx=(T.PAD_SM, T.PAD_XS), pady=T.PAD_XS)

            text_frame = ctk.CTkFrame(row, fg_color="transparent")
            text_frame.pack(side="left", fill="x", expand=True,
                            padx=T.PAD_XS, pady=T.PAD_XS)

            # Primary line: the AdsPower profile name (what the user
            # sees in the AdsPower UI)
            ctk.CTkLabel(
                text_frame, text=name,
                font=T.FONT_BODY, text_color=T.FG_PRIMARY, anchor="w",
            ).pack(anchor="w")

            # Secondary line: ID + username + remark. ID is always
            # shown; username/remark are conditional on AdsPower having
            # them populated.
            sub_parts = [f"ID: {user_id}"]
            if username:
                sub_parts.append(f"username: {username}")
            if remark:
                sub_parts.append(f"remark: {remark[:30]}")
            ctk.CTkLabel(
                text_frame, text="  •  ".join(sub_parts),
                font=T.FONT_SMALL, text_color=T.FG_MUTED, anchor="w",
            ).pack(anchor="w")

            self._profile_rows.append({"profile": prof, "var": var})

    def _set_all_selection(self, value: bool):
        for r in self._profile_rows:
            r["var"].set(value)

    # ──────────────────────────────────────────────────────────────────
    # Import
    # ──────────────────────────────────────────────────────────────────

    def _import_selected(self):
        selected = [
            r["profile"] for r in self._profile_rows if r["var"].get()
        ]
        if not selected:
            messagebox.showwarning(
                "Nothing selected",
                "Tick at least one profile to import.",
            )
            return
        try:
            self._on_import(selected)
        except Exception as e:
            messagebox.showerror("Import failed", str(e))
            return
        self.destroy()
