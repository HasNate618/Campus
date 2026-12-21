"""HTML → readable text for the AI paths (miner corpus, search, agent tools).

Brightspace ships every announcement in two renderings: `Body.Html` (stored
as `body_html`, rendered in the web UI) and `Body.Text` (stored as `body`).
The plain-text copy keeps the anchor LABEL and drops the target — the post
reads "the schedule is available here." with no URL. Stripping the HTML copy
did the same. Rewriting anchors to `label (href)` before tags come off keeps
the link visible to the model, without inventing anything.
"""
from __future__ import annotations

import html as html_mod
import re

_ANCHOR_RE = re.compile(
    r"<a\b[^>]*?\bhref\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))[^>]*>(.*?)</a\s*>",
    re.I | re.S)


def _anchor_text(match: re.Match[str]) -> str:
    raw_href = match.group(1) or match.group(2) or match.group(3) or ""
    href = html_mod.unescape(raw_href).strip()
    label = re.sub(r"<[^>]+>", " ", match.group(4))
    label = re.sub(r"\s+", " ", html_mod.unescape(label)).strip()
    if not href:
        return label
    if href.lower().startswith("mailto:"):
        addr = href[len("mailto:"):].split("?", 1)[0].strip()
        if not addr:
            return label or href
        if not label or label.lower() == addr.lower():
            return label or addr
        return f"{label} ({addr})"
    if not label or label == href:
        return href
    return f"{label} ({href})"


def anchors_to_text(markup: str | None) -> str:
    """`<a href="X">label</a>` → `label (X)`; everything else untouched."""
    return _ANCHOR_RE.sub(_anchor_text, markup or "")
