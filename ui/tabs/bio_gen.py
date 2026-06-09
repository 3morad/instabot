"""
Bio Generator tab - Grok-backed bio generation, edit, and save.

Generation runs on a worker thread (Grok calls block 5-30s) and the result
is delivered back via self.after(0, ...) so the UI stays responsive. Output
is editable before saving — the user can rewrite/trim before committing
to bios.txt.
"""
import os
import threading

import customtkinter as ctk
from tkinter import messagebox

from ui import theme as T
from ui.bio_gen import generate_bios
from ui.widgets import Card, IconButton, PageHeader


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BIOS_FILE = os.path.join(ROOT, "content", "bios.txt")


class BioGenTab(ctk.CTkFrame):
    def __init__(self, parent, settings_tab):
        """settings_tab is passed in so we can pull the Grok API key from
        the same source that workers will see."""
        super().__init__(parent, fg_color=T.BG_PANEL)
        self._settings = settings_tab
        self._build()

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        header = PageHeader(
            self, "Bio Generator",
            "Generate Instagram bios with Grok, edit, then save to content/bios.txt",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        # Controls
        ctrl = Card(self, title="")
        ctrl.grid(row=1, column=0, sticky="ew",
                  padx=T.PAD_MD, pady=T.PAD_SM)

        ctk.CTkLabel(
            ctrl.body, text="Niche / theme:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))
        self._niche = ctk.CTkEntry(
            ctrl.body, width=240,
            placeholder_text="e.g. fitness model, lifestyle",
            fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
        )
        self._niche.pack(side="left", padx=T.PAD_XS)

        ctk.CTkLabel(
            ctrl.body, text="Count:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(T.PAD_MD, T.PAD_SM))
        self._count = ctk.CTkEntry(
            ctrl.body, width=60,
            fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
        )
        self._count.insert(0, "15")
        self._count.pack(side="left")

        self._gen_btn = IconButton(
            ctrl.body, text="Generate",
            width=110, variant="accent",
            command=self._generate,
        )
        self._gen_btn.pack(side="left", padx=T.PAD_MD)

        # Preview
        preview = Card(self, title="Generated bios (editable before saving)")
        preview.grid(row=2, column=0, sticky="nsew",
                     padx=T.PAD_MD, pady=T.PAD_SM)
        self._preview = ctk.CTkTextbox(
            preview.body, font=T.FONT_BODY, wrap="word",
            border_width=1, border_color=T.BORDER,
            fg_color=T.BG_INPUT, text_color=T.FG_PRIMARY,
        )
        self._preview.pack(fill="both", expand=True)

        # Action bar
        actions = Card(self, title="")
        actions.grid(row=3, column=0, sticky="ew",
                     padx=T.PAD_MD, pady=(T.PAD_SM, T.PAD_MD))
        self._status_lbl = ctk.CTkLabel(
            actions.body, text="",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        )
        self._status_lbl.pack(side="left")

        IconButton(
            actions.body, text="Append to bios.txt", width=170,
            command=self._append_bios,
        ).pack(side="right", padx=T.PAD_XS)
        IconButton(
            actions.body, text="Overwrite bios.txt", width=170,
            variant="destructive", command=self._overwrite_bios,
        ).pack(side="right", padx=T.PAD_XS)

    # ──────────────────────────────────────────────────────────────────
    # Generation
    # ──────────────────────────────────────────────────────────────────

    def _generate(self):
        settings = self._settings.get_settings()
        api_key = (
            settings.get("grok_key") or settings.get("gemini_key") or ""
        ).strip()
        if not api_key:
            messagebox.showwarning(
                "API Key missing",
                "Enter your xAI / Grok API key in the Settings tab first.",
            )
            return

        niche = self._niche.get().strip()
        if not niche:
            messagebox.showwarning("Niche missing", "Enter a niche or theme.")
            return

        try:
            count = int(self._count.get())
        except (TypeError, ValueError):
            count = 15

        self._gen_btn.configure(state="disabled", text="Generating…")
        self._status_lbl.configure(
            text="Calling Grok...", text_color=T.FG_SECONDARY,
        )

        # Run off the UI thread so the window doesn't freeze for 5-30s.
        # All UI updates from the worker go through self.after(0, ...).
        def worker():
            try:
                bios = generate_bios(api_key, niche, count)
                result = "\n\n".join(bios)
                self.after(0, lambda: self._show_result(result, len(bios)))
            except Exception as e:
                self.after(0, lambda: self._show_error(str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _show_result(self, text: str, count: int):
        self._preview.delete("1.0", "end")
        self._preview.insert("1.0", text)
        self._status_lbl.configure(
            text=f"✓ Generated {count} bios",
            text_color=T.STATUS_ACTIVE,
        )
        self._gen_btn.configure(state="normal", text="Generate")

    def _show_error(self, msg: str):
        self._status_lbl.configure(
            text=f"Error: {msg[:120]}",
            text_color=T.STATUS_ERROR,
        )
        self._gen_btn.configure(state="normal", text="Generate")

    # ──────────────────────────────────────────────────────────────────
    # Save actions
    # ──────────────────────────────────────────────────────────────────

    def _get_bios_text(self) -> str:
        return self._preview.get("1.0", "end").strip()

    def _append_bios(self):
        text = self._get_bios_text()
        if not text:
            return
        os.makedirs(os.path.dirname(BIOS_FILE), exist_ok=True)
        with open(BIOS_FILE, "a", encoding="utf-8") as f:
            f.write("\n\n" + text)
        messagebox.showinfo("Saved", f"Bios appended to {BIOS_FILE}")

    def _overwrite_bios(self):
        text = self._get_bios_text()
        if not text:
            return
        if not messagebox.askyesno(
            "Overwrite", "This will replace the current bios.txt. Continue?",
        ):
            return
        os.makedirs(os.path.dirname(BIOS_FILE), exist_ok=True)
        with open(BIOS_FILE, "w", encoding="utf-8") as f:
            f.write(text)
        messagebox.showinfo("Saved", "bios.txt overwritten")
