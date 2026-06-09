"""
Reusable widgets that appear across multiple tabs.

These are thin wrappers over CustomTkinter primitives that pull every visual
choice from theme.py. The goal: a tab module never sets a hex color or font
size directly — it composes these widgets.

Components:
    StatusPill   — a small rounded label colored by account.state
    PageHeader   — title + optional subtitle bar at the top of a tab
    Card         — bordered container with optional title
    LabeledEntry — label + entry stacked vertically
    IntEntry     — LabeledEntry that coerces to int on .get()
    IconButton   — small square button (used for ✕ / 📁 / ↻ icons)
    SectionLabel — accent-colored section header
"""
import tkinter as tk

import customtkinter as ctk

from ui import theme as T


# ─────────────────────────────────────────────────────────────────────────────
# StatusPill
# ─────────────────────────────────────────────────────────────────────────────

class StatusPill(ctk.CTkLabel):
    """Rounded badge whose background is colored by account state.
    Created with set_state(state) which pulls the color from theme.status_color.
    """

    def __init__(self, parent, state: str = "pending", **kw):
        super().__init__(
            parent,
            text=state,
            font=T.FONT_LABEL,
            text_color=T.FG_PRIMARY,
            corner_radius=T.RADIUS_SM,
            padx=10, pady=2,
            **kw,
        )
        self.set_state(state)

    def set_state(self, state: str):
        color = T.status_color(state)
        # Slightly muted background so text stays readable. We pass the color
        # itself as fg_color for the label background.
        self.configure(text=state or "pending", fg_color=color,
                       text_color=T.BG_DARK)


# ─────────────────────────────────────────────────────────────────────────────
# PageHeader
# ─────────────────────────────────────────────────────────────────────────────

class PageHeader(ctk.CTkFrame):
    """Title + subtitle bar at the top of every tab. Right-side slot for
    action buttons (Add / Refresh / Export)."""

    def __init__(self, parent, title: str, subtitle: str = "", **kw):
        super().__init__(parent, fg_color="transparent", **kw)
        self.grid_columnconfigure(0, weight=1)

        text_frame = ctk.CTkFrame(self, fg_color="transparent")
        text_frame.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            text_frame, text=title,
            font=T.FONT_TITLE, text_color=T.FG_PRIMARY,
        ).pack(anchor="w")

        if subtitle:
            ctk.CTkLabel(
                text_frame, text=subtitle,
                font=T.FONT_SMALL, text_color=T.FG_SECONDARY,
            ).pack(anchor="w")

        # Slot for action buttons — callers add via .actions
        self.actions = ctk.CTkFrame(self, fg_color="transparent")
        self.actions.grid(row=0, column=1, sticky="e")


# ─────────────────────────────────────────────────────────────────────────────
# Card
# ─────────────────────────────────────────────────────────────────────────────

class Card(ctk.CTkFrame):
    """Bordered, rounded container. Optional title renders as a SectionLabel
    at the top inside the card. Use .body for the inner content frame."""

    def __init__(self, parent, title: str = "", **kw):
        super().__init__(
            parent, fg_color=T.BG_CARD, corner_radius=T.RADIUS_MD, **kw
        )
        if title:
            SectionLabel(self, text=title).pack(
                anchor="w", padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM)
            )

        # Outer frame so callers can pack into .body without disturbing the
        # title spacing rules above.
        self.body = ctk.CTkFrame(self, fg_color="transparent")
        self.body.pack(
            fill="both", expand=True,
            padx=T.PAD_MD, pady=(0 if title else T.PAD_MD, T.PAD_MD),
        )


# ─────────────────────────────────────────────────────────────────────────────
# SectionLabel
# ─────────────────────────────────────────────────────────────────────────────

class SectionLabel(ctk.CTkLabel):
    """Accent-colored section header. Used as the title row inside Card."""

    def __init__(self, parent, text: str, **kw):
        super().__init__(
            parent, text=text,
            font=T.FONT_SECTION, text_color=T.ACCENT, **kw
        )


# ─────────────────────────────────────────────────────────────────────────────
# LabeledEntry / IntEntry
# ─────────────────────────────────────────────────────────────────────────────

class LabeledEntry(ctk.CTkFrame):
    """Label + Entry stacked vertically. Use .get() / .set() to round-trip
    string values."""

    def __init__(self, parent, label: str, default: str = "",
                 width: int = 240, placeholder: str = "", **kw):
        super().__init__(parent, fg_color="transparent", **kw)
        ctk.CTkLabel(
            self, text=label,
            text_color=T.FG_SECONDARY, font=T.FONT_LABEL,
        ).pack(anchor="w")

        self.entry = ctk.CTkEntry(
            self, width=width, height=32,
            placeholder_text=placeholder,
            fg_color=T.BG_INPUT,
            border_color=T.BORDER,
            text_color=T.FG_PRIMARY,
        )
        if default:
            self.entry.insert(0, str(default))
        self.entry.pack(fill="x")

    def get(self) -> str:
        return self.entry.get()

    def set(self, value):
        self.entry.delete(0, "end")
        self.entry.insert(0, str(value))


class IntEntry(LabeledEntry):
    """LabeledEntry that returns int on .get(); empty/invalid → 0."""

    def get(self) -> int:
        try:
            return int(self.entry.get())
        except (ValueError, TypeError):
            return 0


# ─────────────────────────────────────────────────────────────────────────────
# IconButton
# ─────────────────────────────────────────────────────────────────────────────

class IconButton(ctk.CTkButton):
    """Small square button intended for an emoji/icon glyph (✕, 📁, ↻).
    Use the `variant` arg to pull preset colors from theme."""

    VARIANTS = {
        "default":     ("#2A2A2A", "#3A3A3A"),
        "destructive": (T.DESTRUCTIVE, T.DESTRUCTIVE_HOVER),
        "success":     (T.SUCCESS, T.SUCCESS_HOVER),
        "accent":      (T.ACCENT, T.ACCENT_HOVER),
        "info":        (T.INFO, T.INFO_HOVER),
    }

    def __init__(self, parent, text: str, command=None, variant: str = "default",
                 width: int = 32, **kw):
        fg, hover = self.VARIANTS.get(variant, self.VARIANTS["default"])
        super().__init__(
            parent, text=text, width=width, height=32,
            fg_color=fg, hover_color=hover,
            text_color=T.FG_PRIMARY, corner_radius=T.RADIUS_SM,
            command=command, **kw,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Sidebar nav button
# ─────────────────────────────────────────────────────────────────────────────

class SidebarButton(ctk.CTkButton):
    """Left-justified nav entry in the sidebar. Toggles between active and
    inactive styling via .set_active(bool)."""

    def __init__(self, parent, text: str, icon: str = "", command=None, **kw):
        label = f"  {icon}  {text}" if icon else f"  {text}"
        super().__init__(
            parent,
            text=label,
            anchor="w",
            height=42,
            corner_radius=T.RADIUS_SM,
            fg_color="transparent",
            hover_color=T.BG_CARD,
            text_color=T.FG_SECONDARY,
            font=T.FONT_BODY,
            command=command,
            **kw,
        )
        self._active = False

    def set_active(self, active: bool):
        self._active = active
        if active:
            self.configure(
                fg_color=T.BG_CARD,
                text_color=T.ACCENT,
                hover_color=T.BG_CARD,
            )
        else:
            self.configure(
                fg_color="transparent",
                text_color=T.FG_SECONDARY,
                hover_color=T.BG_CARD,
            )


# ─────────────────────────────────────────────────────────────────────────────
# Stat tile (used on Dashboard)
# ─────────────────────────────────────────────────────────────────────────────

class StatTile(ctk.CTkFrame):
    """Big-number tile for the dashboard. Top: label, bottom: value."""

    def __init__(self, parent, label: str, value: str = "0",
                 value_color: str = None, **kw):
        super().__init__(
            parent, fg_color=T.BG_CARD, corner_radius=T.RADIUS_MD,
            border_width=1, border_color=T.BORDER, **kw,
        )
        ctk.CTkLabel(
            self, text=label.upper(),
            font=T.FONT_SMALL, text_color=T.FG_SECONDARY,
        ).pack(anchor="w", padx=T.PAD_MD, pady=(T.PAD_MD, 0))

        self._value_lbl = ctk.CTkLabel(
            self, text=str(value),
            font=(T.FONT_FAMILY, 28, "bold"),
            text_color=value_color or T.FG_PRIMARY,
        )
        self._value_lbl.pack(anchor="w", padx=T.PAD_MD, pady=(0, T.PAD_MD))

    def set_value(self, value, color: str = None):
        self._value_lbl.configure(
            text=str(value),
            text_color=color or T.FG_PRIMARY,
        )
