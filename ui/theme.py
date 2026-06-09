"""
Design tokens for the InstaBot GUI.

Per the brief: no hex colors anywhere outside this file. Every color, font
size, padding value, corner radius, and weight pulls from here. If you need
to recolor or restyle the app, this is the only file you should be editing.

Naming convention:
    BG_*      backgrounds (darkest → lightest)
    FG_*      foreground / text colors
    ACCENT_*  brand / interactive accents
    STATUS_*  state indicator colors (account state badges, log lines)
    PAD_*     paddings (xs/sm/md/lg/xl)
    RADIUS_*  corner radii
    FONT_*    font tuples (family, size, [weight])
"""


# ─────────────────────────────────────────────────────────────────────────────
# Color palette — Instagram-inspired, dark theme
# ─────────────────────────────────────────────────────────────────────────────

# Backgrounds, dark to less-dark
BG_DARK    = "#0A0A0A"   # window bg
BG_PANEL   = "#141414"   # main content area
BG_SIDEBAR = "#0F0F0F"   # left nav
BG_CARD    = "#1E1E1E"   # cards / sections inside content
BG_CARD_2  = "#262626"   # nested cards / row-stripe alternate
BG_INPUT   = "#1A1A1A"   # entry/textbox fields

# Borders / dividers
BORDER       = "#2A2A2A"
BORDER_FOCUS = "#444444"

# Foreground
FG_PRIMARY   = "#F5F5F5"  # main text
FG_SECONDARY = "#AAAAAA"  # labels, captions
FG_MUTED     = "#666666"  # placeholders, disabled-ish text
FG_DISABLED  = "#444444"

# Brand accent — IG gradient is too noisy for a dark UI; use a single warm
# pink that reads as "Instagram-y" without dominating.
ACCENT          = "#E1306C"
ACCENT_HOVER    = "#F04081"
ACCENT_MUTED    = "#722339"   # for non-interactive accent fills

# Secondary action accents (non-IG-pink)
INFO            = "#4A9EFF"
INFO_HOVER      = "#5FB0FF"

# Status indicators (account state badges, log lines)
STATUS_PENDING       = "#888888"
STATUS_RUNNING       = "#FFAA00"
STATUS_ACTIVE        = "#44DD88"
STATUS_WARMUP        = "#4A9EFF"
STATUS_SETUP         = "#9966FF"
STATUS_ERROR         = "#FF4444"
STATUS_INVALID       = "#FF6622"
STATUS_COOLDOWN      = "#FFB347"
STATUS_VERIFICATION  = "#FF2255"   # red, intentionally screaming
STATUS_DONE          = "#4488FF"

# Destructive / confirmation
DESTRUCTIVE       = "#882222"
DESTRUCTIVE_HOVER = "#AA3333"
SUCCESS           = "#1A7A1A"
SUCCESS_HOVER     = "#22994A"


# ─────────────────────────────────────────────────────────────────────────────
# Typography
# ─────────────────────────────────────────────────────────────────────────────

# CustomTkinter accepts tuples (family, size) or (family, size, weight).
# Family stays "Segoe UI" on Windows; CTk falls back gracefully on macOS/Linux.
FONT_FAMILY = "Segoe UI"

FONT_TITLE      = (FONT_FAMILY, 18, "bold")
FONT_SECTION    = (FONT_FAMILY, 13, "bold")
FONT_BODY       = (FONT_FAMILY, 12)
FONT_BODY_BOLD  = (FONT_FAMILY, 12, "bold")
FONT_LABEL      = (FONT_FAMILY, 11)
FONT_SMALL      = (FONT_FAMILY, 10)
FONT_MONO       = ("Consolas", 11)


# ─────────────────────────────────────────────────────────────────────────────
# Spacing & radii (in pixels)
# ─────────────────────────────────────────────────────────────────────────────

PAD_XS = 2
PAD_SM = 6
PAD_MD = 12
PAD_LG = 18
PAD_XL = 28

RADIUS_SM = 4
RADIUS_MD = 8
RADIUS_LG = 12

# Sidebar dimensions
SIDEBAR_WIDTH = 200
HEADER_HEIGHT = 56


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def status_color(state: str) -> str:
    """Map an account.state value → status color. Used by the Accounts tab,
    Dashboard, and Logs tab badges. Falls back to PENDING for unknown states."""
    return {
        "pending":            STATUS_PENDING,
        "running":            STATUS_RUNNING,
        "active":             STATUS_ACTIVE,
        "warmup":             STATUS_WARMUP,
        "setup":              STATUS_SETUP,
        "error":              STATUS_ERROR,
        "invalid":            STATUS_INVALID,
        "cooldown":           STATUS_COOLDOWN,
        "needs_verification": STATUS_VERIFICATION,
        "done":               STATUS_DONE,
    }.get((state or "").lower(), STATUS_PENDING)
