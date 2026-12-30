from __future__ import annotations

import html
import re
from typing import Any

from app.services.normalizer import extract_urls

# Map both Telethon class names and Bot API entity type strings -> (open_tag, close_tag)
_ENTITY_TAG_MAP: dict[str, str] = {
    "bold": "b",
    "MessageEntityBold": "b",
    "italic": "i",
    "MessageEntityItalic": "i",
    "strikethrough": "s",
    "strike": "s",
    "MessageEntityStrike": "s",
    "underline": "u",
    "MessageEntityUnderline": "u",
    "code": "code",
    "MessageEntityCode": "code",
    "pre": "pre",
    "MessageEntityPre": "pre",
    "spoiler": "tg-spoiler",
    "MessageEntitySpoiler": "tg-spoiler",
    "blockquote": "blockquote",
    "MessageEntityBlockquote": "blockquote",
}

_SAFE_TAG_RE = re.compile(r"(</?(?:b|i|s|u|code|pre|tg-spoiler|blockquote|a)(?:\s+href=\"[^\"]*\")?>)", re.IGNORECASE)


def _entity_info(ent: Any) -> tuple[int, int, str, str | None] | None:
    if isinstance(ent, dict):
        offset = ent.get("offset")
        length = ent.get("length")
        etype = str(ent.get("type") or "")
        url = ent.get("url")
    else:
        offset = getattr(ent, "offset", None)
        length = getattr(ent, "length", None)
        etype = type(ent).__name__
        url = getattr(ent, "url", None)

    if not isinstance(offset, int) or not isinstance(length, int) or length <= 0:
        return None
    if etype in ("text_link", "MessageEntityTextUrl") and url:
        return offset, length, "a", str(url)
    tag = _ENTITY_TAG_MAP.get(etype)
    if tag:
        return offset, length, tag, None
    return None


def entities_to_html(text: str, entities: list[Any] | None) -> str | None:
    """
    Convert Telegram plain text + formatting entities (Telethon OR Bot API) into valid,
    escaped Telegram Bot API HTML using exact UTF-16 code-unit offsets (handles emojis safely!).
    Returns None when there are no supported formatting entities.
    """
    if not text or not entities:
        return None

    parsed: list[tuple[int, int, str, str | None]] = []
    for ent in entities:
        info = _entity_info(ent)
        if info is not None:
            parsed.append(info)
    if not parsed:
        return None

    # Encode text to UTF-16-LE so offsets match Telegram's exact UTF-16 unit indexing
    utf16 = text.encode("utf-16-le")
    total_units = len(utf16) // 2

    # Build open/close events at UTF-16 boundaries
    events: dict[int, list[tuple[str, int, int, str, str | None]]] = {}
    for idx, (off, length, tag, url) in enumerate(parsed):
        start = max(0, min(off, total_units))
        end = max(start, min(off + length, total_units))
        if end <= start:
            continue
        events.setdefault(start, []).append(("open", end, idx, tag, url))
        events.setdefault(end, []).append(("close", start, idx, tag, url))

    if not events:
        return None

    boundaries = sorted(events.keys())
    if 0 not in boundaries:
        boundaries.insert(0, 0)
    if total_units not in boundaries:
        boundaries.append(total_units)

    def _open_str(tag: str, url: str | None) -> str:
        if tag == "a" and url:
            safe_u = html.escape(url, quote=True)
            return f'<a href="{safe_u}">'
        return f"<{tag}>"

    out: list[str] = []
    active_stack: list[tuple[int, str, str | None]] = []  # (idx, tag, url)

    for pos_i, pos in enumerate(boundaries):
        if pos in events:
            evs = events[pos]
            closes = [e for e in evs if e[0] == "close"]
            opens = [e for e in evs if e[0] == "open"]

            # Properly unwind & reopen overlapping nested entities so HTML stays strictly valid
            if closes:
                close_ids = {e[2] for e in closes}
                reopen: list[tuple[int, str, str | None]] = []
                while active_stack and any(item[0] in close_ids for item in active_stack):
                    top = active_stack.pop()
                    out.append(f"</{top[1]}>")
                    if top[0] not in close_ids:
                        reopen.append(top)
                for item in reversed(reopen):
                    out.append(_open_str(item[1], item[2]))
                    active_stack.append(item)

            # Open longer spans first so shorter inner spans nest cleanly
            opens.sort(key=lambda e: (-e[1], e[2]))
            for _kind, _end, idx, tag, url in opens:
                out.append(_open_str(tag, url))
                active_stack.append((idx, tag, url))

        if pos_i + 1 < len(boundaries):
            nxt = boundaries[pos_i + 1]
            chunk = utf16[pos * 2 : nxt * 2].decode("utf-16-le", errors="replace")
            if chunk:
                out.append(html.escape(chunk))

    while active_stack:
        top = active_stack.pop()
        out.append(f"</{top[1]}>")

    result = "".join(out).strip()
    return result or None


def apply_promo_filters_html(
    html_text: str,
    blacklist_phrases: list[str] | None,
    replace_rules: dict[str, str] | None,
) -> str:
    """
    Strip lines matching blacklisted phrases and apply case-insensitive replacements
    ONLY to visible text segments (never corrupting HTML tags or attributes).
    """
    bl = [p.strip().lower() for p in (blacklist_phrases or []) if p and p.strip()]
    lines = html_text.splitlines()
    kept_lines: list[str] = []
    # Track tags opened on kept lines vs. opened on dropped lines so dropped lines
    # never leak <b>/<i>/<s> onto subsequent lines or leave orphan closing tags.
    open_stack: list[tuple[str, str, bool]] = []  # (tag_name, open_tag_html, emitted)

    for line in lines:
        plain_line = html.unescape(_SAFE_TAG_RE.sub("", line))
        is_dropped = bool(bl and any(phrase in plain_line.lower() for phrase in bl))

        if is_dropped:
            # Advance open_stack across the dropped line; any emitted tag closed here
            # must be closed on the previous kept line so it doesn't bleed downward.
            close_on_prev: list[str] = []
            for part in _SAFE_TAG_RE.split(line):
                if not part or not _SAFE_TAG_RE.fullmatch(part):
                    continue
                if part.startswith("</"):
                    tag = part[2:-1].strip().lower()
                    if open_stack and open_stack[-1][0] == tag:
                        t_name, _t_open, emitted = open_stack.pop()
                        if emitted:
                            close_on_prev.append(f"</{t_name}>")
                else:
                    t_name = part[1:-1].split()[0].strip().lower()
                    open_stack.append((t_name, part, False))
            if close_on_prev and kept_lines:
                kept_lines[-1] = kept_lines[-1] + "".join(close_on_prev)
            continue

        # Prepend any still-open tags that were opened inside a previously dropped line
        prefix_parts: list[str] = []
        for idx, (t_name, t_open, emitted) in enumerate(open_stack):
            if not emitted:
                prefix_parts.append(t_open)
                open_stack[idx] = (t_name, t_open, True)

        kept_line = "".join(prefix_parts) + line
        for part in _SAFE_TAG_RE.split(line):
            if not part or not _SAFE_TAG_RE.fullmatch(part):
                continue
            if part.startswith("</"):
                tag = part[2:-1].strip().lower()
                if open_stack and open_stack[-1][0] == tag:
                    open_stack.pop()
            else:
                t_name = part[1:-1].split()[0].strip().lower()
                open_stack.append((t_name, part, True))
        kept_lines.append(kept_line)

    result = "\n".join(kept_lines).strip()

    if replace_rules:
        parts = _SAFE_TAG_RE.split(result)
        for i in range(0, len(parts), 2):  # even indices are text nodes, odd are tags
            seg = parts[i]
            for find_str, repl_str in replace_rules.items():
                if find_str:
                    esc_find = html.escape(find_str)
                    esc_repl = html.escape(str(repl_str))
                    seg = re.sub(re.escape(esc_find), esc_repl, seg, flags=re.IGNORECASE)
            parts[i] = seg
        result = "".join(parts)

    return _ensure_balanced_tags(result.strip())


def swap_urls_in_html(
    html_text: str,
    *,
    raw_text: str,
    converted_text: str | None,
    raw_url: str | None,
    affiliate_url: str | None,
) -> str | None:
    """
    Replace original URLs (both visible text and href attributes) with converted affiliate URLs.
    Returns None if multi-URL conversion changed URL count and cannot be safely paired,
    so callers can fall back to escaped converted_text without ever leaking an unconverted link.
    """
    pairs: list[tuple[str, str]] = []
    orig_urls = list(dict.fromkeys(extract_urls(raw_text or "")))
    if converted_text:
        conv_urls = extract_urls(converted_text)
        if len(orig_urls) == len(conv_urls):
            pairs = [(o, c) for o, c in zip(orig_urls, conv_urls) if o != c]
        elif orig_urls and conv_urls and not (len(orig_urls) == 1 and raw_url and affiliate_url and affiliate_url != raw_url):
            return None
    if not pairs and raw_url and affiliate_url and affiliate_url != raw_url:
        pairs = [(raw_url, affiliate_url)]

    if not pairs:
        return html_text

    out = html_text
    for orig, new in sorted(pairs, key=lambda p: len(p[0]), reverse=True):
        esc_orig = html.escape(orig, quote=True)
        esc_new = html.escape(new, quote=True)
        out = out.replace(esc_orig, esc_new)
        if orig != esc_orig:
            out = out.replace(orig, esc_new)
    return out


def strip_html_tags(html_text: str) -> str:
    """Convert Telegram HTML back into plain unescaped text (used for 400 parse-entity fallback)."""
    return html.unescape(_SAFE_TAG_RE.sub("", html_text or ""))


def truncate_html(html_text: str, max_length: int) -> str:
    """
    Safely truncate Telegram HTML to at most max_length characters without splitting
    tags or HTML entities, and close any still-open tags afterwards.
    """
    if len(html_text) <= max_length:
        return html_text
    target = max(1, max_length - 1)  # reserve 1 char for '…'
    parts = _SAFE_TAG_RE.split(html_text)
    out: list[str] = []
    open_stack: list[str] = []
    used = 0
    for part in parts:
        if not part:
            continue
        if _SAFE_TAG_RE.fullmatch(part):
            closing_overhead = sum(len(t) + 3 for t in open_stack)
            if part.startswith("</"):
                tag = part[2:-1].strip().lower()
                if open_stack and open_stack[-1] == tag and used + len(part) <= max_length:
                    open_stack.pop()
                    out.append(part)
                    used += len(part)
            else:
                tag_name = part[1:-1].split()[0].strip().lower()
                new_overhead = closing_overhead + len(tag_name) + 3
                if used + len(part) + new_overhead >= target:
                    break
                open_stack.append(tag_name)
                out.append(part)
                used += len(part)
        else:
            closing_overhead = sum(len(t) + 3 for t in open_stack)
            budget = target - used - closing_overhead
            if budget <= 0:
                break
            if len(part) <= budget:
                out.append(part)
                used += len(part)
            else:
                sliced = part[:budget]
                # Avoid slicing an HTML entity like '&amp;' in half
                amp = sliced.rfind("&")
                if amp != -1 and ";" not in sliced[amp:]:
                    sliced = sliced[:amp]
                out.append(sliced)
                used += len(sliced)
                break
    out.append("…")
    while open_stack:
        out.append(f"</{open_stack.pop()}>")
    return "".join(out)


def _ensure_balanced_tags(html_text: str) -> str:
    """Close any dangling tags left if a blacklisted line cut across a multiline entity."""
    stack: list[str] = []
    cleaned_parts: list[str] = []
    for part in _SAFE_TAG_RE.split(html_text):
        if not part:
            continue
        if part.startswith("<") and part.endswith(">"):
            if part.startswith("</"):
                tag = part[2:-1].strip().lower()
                if stack and stack[-1] == tag:
                    stack.pop()
                    cleaned_parts.append(part)
                # Drop unmatched closing tag
            else:
                tag_name = part[1:-1].split()[0].strip().lower()
                stack.append(tag_name)
                cleaned_parts.append(part)
        else:
            cleaned_parts.append(part)
    while stack:
        cleaned_parts.append(f"</{stack.pop()}>")
    return "".join(cleaned_parts)


def append_missing_urls_html(html_text: str, full_plain_text: str) -> str:
    """Append any hidden inline URLs added to raw_text that aren't already in html_text."""
    if not html_text:
        return html_text
    extra = [u for u in extract_urls(full_plain_text) if html.escape(u, quote=True) not in html_text and u not in html_text]
    if not extra:
        return html_text
    return f"{html_text}\n" + "\n".join(html.escape(u) for u in extra)
