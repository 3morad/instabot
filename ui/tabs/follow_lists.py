"""
Follow Lists tab — manage named lists of @handles.

Each list is a (name, handles) row in the follow_lists table. Accounts
reference a list by name via the follow_list column on accounts.txt; the
warmup task reads it and uses the handles as warmup targets.
"""
import os

import customtkinter as ctk
from tkinter import messagebox

import data.db as db
from ui import theme as T
from ui.widgets import Card, IconButton, PageHeader, SectionLabel


_PLACEHOLDER = "Type handles here, one per line\n@handle or instagram.com/handle"


class FollowListsTab(ctk.CTkFrame):
    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        self._placeholder_active = True
        self._build()
        self._refresh_lists()

    # ──────────────────────────────────────────────────────────────────
    # Layout
    # ──────────────────────────────────────────────────────────────────

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        header = PageHeader(
            self, "Follow Lists",
            "Named handle collections used for per-account warmup targeting",
        )
        header.grid(row=0, column=0, sticky="ew",
                    padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM))

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew",
                  padx=T.PAD_MD, pady=(0, T.PAD_MD))
        body.grid_columnconfigure(0, weight=2)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        # Left: editor
        editor = Card(body, title="Editor")
        editor.grid(row=0, column=0, sticky="nsew", padx=(0, T.PAD_SM))

        name_row = ctk.CTkFrame(editor.body, fg_color="transparent")
        name_row.pack(fill="x", pady=(0, T.PAD_SM))
        ctk.CTkLabel(
            name_row, text="List name:",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(side="left", padx=(0, T.PAD_SM))
        self._name_entry = ctk.CTkEntry(
            name_row, width=220, placeholder_text="e.g. US Models",
            fg_color=T.BG_INPUT, border_color=T.BORDER, text_color=T.FG_PRIMARY,
        )
        self._name_entry.pack(side="left")

        IconButton(
            name_row, text="Save", width=80, variant="accent",
            command=self._save_list,
        ).pack(side="left", padx=T.PAD_SM)
        IconButton(
            name_row, text="Delete", width=80, variant="destructive",
            command=self._delete_list,
        ).pack(side="left", padx=T.PAD_XS)

        ctk.CTkLabel(
            editor.body, text="Handles (one per line):",
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(anchor="w", pady=(T.PAD_SM, T.PAD_XS))

        self._handles_box = ctk.CTkTextbox(
            editor.body, font=T.FONT_BODY,
            border_width=1, border_color=T.BORDER,
            fg_color=T.BG_INPUT, text_color=T.FG_PRIMARY,
        )
        self._handles_box.pack(fill="both", expand=True)
        self._handles_box.insert("1.0", _PLACEHOLDER)
        self._handles_box.bind("<FocusIn>",  self._clear_placeholder)
        self._handles_box.bind("<FocusOut>", self._restore_placeholder)

        self._status_lbl = ctk.CTkLabel(
            editor.body, text="",
            text_color=T.STATUS_ACTIVE, font=T.FONT_LABEL,
        )
        self._status_lbl.pack(anchor="w", pady=(T.PAD_SM, 0))

        # Right: saved lists
        right = Card(body, title="Saved Lists")
        right.grid(row=0, column=1, sticky="nsew", padx=(T.PAD_SM, 0))

        self._list_scroll = ctk.CTkScrollableFrame(
            right.body, fg_color="transparent",
        )
        self._list_scroll.pack(fill="both", expand=True)

        IconButton(
            right.body, text="↻ Refresh",
            width=160, command=self._refresh_lists,
        ).pack(pady=T.PAD_SM)

    # ──────────────────────────────────────────────────────────────────
    # Placeholder handling
    # ──────────────────────────────────────────────────────────────────

    def _clear_placeholder(self, _event=None):
        if self._placeholder_active:
            self._handles_box.delete("1.0", "end")
            self._placeholder_active = False

    def _restore_placeholder(self, _event=None):
        if not self._handles_box.get("1.0", "end").strip():
            self._handles_box.insert("1.0", _PLACEHOLDER)
            self._placeholder_active = True

    # ──────────────────────────────────────────────────────────────────
    # List actions
    # ──────────────────────────────────────────────────────────────────

    def _refresh_lists(self):
        for w in self._list_scroll.winfo_children():
            w.destroy()
        try:
            db.init_db()
            names = db.list_follow_lists()
        except Exception:
            names = []
        if not names:
            ctk.CTkLabel(
                self._list_scroll, text="(no saved lists)",
                text_color=T.FG_MUTED, font=T.FONT_LABEL,
            ).pack(pady=T.PAD_MD)
            return
        for name in names:
            ctk.CTkButton(
                self._list_scroll, text=name, anchor="w",
                fg_color="transparent", hover_color=T.BG_CARD_2,
                text_color=T.FG_PRIMARY, font=T.FONT_BODY,
                command=lambda n=name: self._load_list(n),
            ).pack(fill="x", pady=1)

    def _load_list(self, name: str):
        db.init_db()
        handles = db.get_follow_list(name)
        self._name_entry.delete(0, "end")
        self._name_entry.insert(0, name)
        self._handles_box.delete("1.0", "end")
        self._handles_box.insert("1.0", "\n".join(handles))
        self._placeholder_active = False

    def _save_list(self):
        name = self._name_entry.get().strip()
        if not name:
            messagebox.showwarning("Missing name", "Enter a list name")
            return

        # Defensive: if the user pasted a handle into the name field by
        # mistake, move it into the handles box and derive a clean name.
        if name.startswith("@") or "instagram." in name:
            if self._placeholder_active:
                self._handles_box.delete("1.0", "end")
                self._placeholder_active = False
            self._handles_box.insert("end", name + "\n")
            name = name.lstrip("@").rstrip("/").split("/")[-1]
            self._name_entry.delete(0, "end")
            self._name_entry.insert(0, name)

        raw = "" if self._placeholder_active else self._handles_box.get("1.0", "end").strip()
        handles = [h.strip() for h in raw.splitlines() if h.strip()]
        if not handles:
            messagebox.showwarning("Empty list", "Add at least one handle")
            return

        db.init_db()
        db.save_follow_list(name, handles)
        self._status_lbl.configure(text=f"✓ Saved '{name}' ({len(handles)} handles)")
        self.after(3000, lambda: self._status_lbl.configure(text=""))
        self._refresh_lists()

    def _delete_list(self):
        name = self._name_entry.get().strip()
        if not name:
            return
        if messagebox.askyesno("Delete", f"Delete list '{name}'?"):
            db.init_db()
            db.delete_follow_list(name)
            self._handles_box.delete("1.0", "end")
            self._handles_box.insert("1.0", _PLACEHOLDER)
            self._placeholder_active = True
            self._name_entry.delete(0, "end")
            self._refresh_lists()
