"""
Bio generator. Powers the Bio Generator tab.

The API surface is just generate_bios(api_key, niche, count) — the tab module
calls it on a worker thread and renders the result. The LLM provider lives
behind core/llm.py; this module just owns the prompt + response parsing.
"""
from __future__ import annotations

import re


def generate_bios(api_key: str, niche: str, count: int = 15) -> list[str]:
    """Generate `count` short Instagram bios for the given niche/persona.

    Raises on missing arguments so the UI can show a red status line.
    On a successful but empty LLM response, returns an empty list.
    Returns list of bio strings (1-3 lines each, with emojis).
    """
    if not api_key:
        raise ValueError("LLM API key is required (set Grok key in Settings)")
    if not niche.strip():
        raise ValueError("Niche cannot be empty")

    count = max(1, min(50, int(count)))

    prompt = (
        f"Generate {count} different Instagram bios for a {niche.strip()} account. "
        "Each bio should:\n"
        "- be 1-3 short lines\n"
        "- mix Gen Z slang and natural language\n"
        "- use 2-4 emojis placed naturally (not piled up)\n"
        "- feel like a real person wrote it, not a marketing template\n"
        "- vary in tone (some flirty, some confident, some funny, some chill)\n"
        "- avoid hashtags\n"
        "\n"
        f"Output exactly {count} bios, separated by '---' on its own line. "
        "No numbering, no extra commentary, just the bios."
    )

    from core.llm import complete as _llm_complete
    text = _llm_complete(
        prompt,
        api_key=api_key,
        temperature=1.0,
        max_tokens=2000,
        timeout=45,
    )
    if not text:
        return []

    # Split on the --- separator (allowing extra whitespace around it).
    raw_bios = re.split(r"\n\s*---\s*\n", text.strip())

    bios = []
    for b in raw_bios:
        b = b.strip()
        if not b:
            continue
        # Strip leading "1." / "1)" if the model numbered them anyway
        b = re.sub(r"^\s*\d+[.\)]\s*", "", b)
        # Strip surrounding quotes
        b = b.strip('"').strip("'")
        if b:
            bios.append(b)

    return bios
