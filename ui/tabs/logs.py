"""
Logs tab — color-coded live viewer of per-account log files.

Polls logs/<username>.log every 2 seconds, appending only new bytes (so we
don't redraw the whole file on each tick). Color-codes lines by content:
    ✓ / "ok"           → green (success)
    ✗ / "fail" / err   → red (failure)
    ⚠ / "warn"         → yellow (warning)
    everything else    → muted gray
"""
import os

import customtkinter as ctk

from ui import theme as T
from ui.widgets import Card, IconButton, PageHeader


LOGS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "logs",
)


class LogsTab(ctk.CTkFrame):
    POLL_MS = 2000

    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        self._current_file = None
        self._last_size = 0
        self._polling = False

        self._build()
        self._refresh_accounts()
        self._start_poll()

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # Header
        header = PageHeader(
            self, "Logs",
            "Live per-account logs — color-coded by status",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        # Toolbar
        bar = Card(self, title="")
        bar.grid(row=1, column=0, sticky="ew",
                 padx=T.PAD_MD, pady=T.PAD_SM)

        ctk.CTkLabel(
            bar.body, text="Account:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))

        self._selector = ctk.CTkOptionMenu(
            bar.body, values=["(none)"], width=220,
            command=self._switch_log,
            fg_color=T.BG_INPUT,
            button_color=T.BG_CARD_2,
            button_hover_color=T.BORDER_FOCUS,
            text_color=T.FG_PRIMARY,
        )
        self._selector.pack(side="left")

        IconButton(
            bar.body, text="↻", command=self._refresh_accounts, width=32,
        ).pack(side="left", padx=T.PAD_SM)

        IconButton(
            bar.body, text="Clear view", width=100,
            command=lambda: self._log_box.delete("1.0", "end"),
        ).pack(side="left", padx=T.PAD_SM)

        IconButton(
            bar.body, text="Open folder", width=110,
            command=self._open_logs_folder,
        ).pack(side="right")

        # Log box (pure Text widget — CTkTextbox doesn't support tag config
        # which we need for color-coding lines).
        log_card = Card(self, title="")
        log_card.grid(row=2, column=0, sticky="nsew",
                      padx=T.PAD_MD, pady=(T.PAD_SM, T.PAD_MD))

        import tkinter as tk
        self._log_box = tk.Text(
            log_card.body,
            bg=T.BG_INPUT, fg=T.FG_PRIMARY,
            insertbackground=T.FG_PRIMARY,
            relief="flat",
            font=T.FONT_MONO,
            wrap="none",
            borderwidth=0,
        )
        self._log_box.pack(fill="both", expand=True)

        # Tag styles for color-coded lines
        self._log_box.tag_configure("ok",   foreground=T.STATUS_ACTIVE)
        self._log_box.tag_configure("fail", foreground=T.STATUS_ERROR)
        self._log_box.tag_configure("warn", foreground=T.STATUS_COOLDOWN)
        self._log_box.tag_configure("muted", foreground=T.FG_MUTED)

    # ──────────────────────────────────────────────────────────────────
    # Account selector
    # ──────────────────────────────────────────────────────────────────

    def _refresh_accounts(self):
        os.makedirs(LOGS_DIR, exist_ok=True)
        files = sorted(
            f[:-4] for f in os.listdir(LOGS_DIR) if f.endswith(".log")
        )
        if files:
            self._selector.configure(values=files)
            # If nothing was selected yet, select the first
            if self._selector.get() == "(none)":
                self._selector.set(files[0])
                self._switch_log(files[0])
        else:
            self._selector.configure(values=["(none)"])

    def _switch_log(self, username):
        path = os.path.join(LOGS_DIR, f"{username}.log")
        if os.path.exists(path):
            self._current_file = path
            self._last_size = 0
            self._log_box.delete("1.0", "end")
            self._read_log()

    # ──────────────────────────────────────────────────────────────────
    # Polling
    # ──────────────────────────────────────────────────────────────────

    def _start_poll(self):
        self._polling = True
        self._poll()

    def _poll(self):
        if not self._polling:
            return
        # Skip disk I/O + Text-widget inserts when the tab is hidden.
        # The Text widget keeps its scrollback so coming back to the tab
        # via on_tab_shown catches up immediately.
        try:
            app = self.winfo_toplevel()
            is_visible = (
                getattr(app, "is_current_tab", None)
                and app.is_current_tab("logs")
            )
        except Exception:
            is_visible = True
        if is_visible:
            try:
                self._read_log()
            except Exception:
                pass
        self.after(self.POLL_MS, self._poll)

    def on_tab_shown(self):
        try:
            self._read_log()
        except Exception:
            pass

    def stop_poll(self):
        self._polling = False

    def _read_log(self):
        if not self._current_file or not os.path.exists(self._current_file):
            return
        size = os.path.getsize(self._current_file)
        if size <= self._last_size:
            return
        with open(self._current_file, "r", encoding="utf-8", errors="replace") as f:
            f.seek(self._last_size)
            new_text = f.read()
        if not new_text:
            return

        # Insert line by line so we can apply tags per-line.
        for line in new_text.splitlines(keepends=True):
            tag = self._classify(line)
            self._log_box.insert("end", line, tag)
        self._log_box.see("end")
        self._last_size = size

    @staticmethod
    def _classify(line: str) -> str:
        low = line.lower()
        if any(m in low for m in ("[error]", "fail", "✗", " error ", "exception")):
            return "fail"
        if any(m in low for m in ("[warning]", "warn", "⚠")):
            return "warn"
        if any(m in low for m in ("ok ", " ok\n", " ok|", "✓", "complete", "published")):
            return "ok"
        return "muted"

    # ──────────────────────────────────────────────────────────────────
    # Actions
    # ──────────────────────────────────────────────────────────────────

    def _open_logs_folder(self):
        try:
            os.startfile(LOGS_DIR)  # Windows-specific; fine — we ship for Windows.
        except Exception:
            pass
